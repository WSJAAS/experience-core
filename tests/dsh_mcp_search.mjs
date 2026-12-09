import assert from 'node:assert/strict'
import { mkdtemp, writeFile, unlink, rm, rmdir } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import * as search from '../tools/dsh_mcp_search.mjs'

// Supply the installed DSH package directory; the test never starts its model or MCP servers.
const fromDsh = createRequire(resolve(process.argv[2], 'package.json'))
const component = name => import(pathToFileURL(fromDsh.resolve('@deepseek-ai/' + name)))
const { Context } = await component('cordis')
const { createScope } = await component('dsh-scope')
const { default: SystemPrompt } = await component('dsh-system-prompt')
const { default: ToolsService } = await component('dsh-tools')
const native = await component('dsh-tool-executor-native')
const ctx = new Context()
const liveAgents = []
ctx.provide('agents', { list: () => liveAgents })
for (const plugin of [SystemPrompt, ToolsService, native]) {
  const fiber = ctx.plugin(plugin)
  await fiber.inertia
}
let executions = 0
const output = { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] }
function register(name) {
  return ctx.tools.register({ name, description: name, parameters: { type: 'object', properties: {} },
    output, async execute() { executions++; return name } })
}
const read = 'mcp__demo__read'
const write = 'mcp__demo__write'
const secret = 'mcp__private__secret'
for (const id of [read, write, secret, 'standalone', 'mcp__fluxdown__discover']) register(id)
let loopCtx
await ctx.inject(['tools', 'systemPrompt'], injected => { loopCtx = injected })
function agent(id) {
  const agent = { id, status: 'idle' }
  agent.ctx = createScope(loopCtx, agent).ctx
  return agent
}
const alice = agent('a')
const bob = agent('b')
alice.ctx.tools.restrict({ deny: [secret] })
const signal = new AbortController().signal
async function declarations(agent) {
  const toolSet = await ctx.tools.resolve({ agent, signal, modelSelection: {} })
  try { return (await ctx.systemPrompt.assemble({ scope: agent, toolSet })).tools.map(tool => tool.name) }
  finally { toolSet.dispose() }
}
let seq = 0
async function call(agent, name, args) {
  const toolSet = await ctx.tools.resolve({ agent, signal, modelSelection: {} })
  try {
    const calls = [{ type: 'tool-call', id: 'test-' + ++seq, name, arguments: JSON.stringify(args) }]
    const result = await ctx.tools.execute({ agent, toolSet, calls, signal })
    return result.results[0].result
  } finally { toolSet.dispose() }
}
const entry = 'search_mcp_tools'
const decisions = []
let gate = 'ask'
ctx.on('tools/pre-execute', (exec, next) => {
  decisions.push(exec.name)
  return exec.name === write ? { kind: gate, reason: 'native approval policy' } : next()
})
const originalAsk = (await call(alice, write, {})).isError
executions = 0
const searchFiber = ctx.plugin(search)
await searchFiber.inertia
for (const agent of [alice, bob]) await ctx.serial('agent/created', { agent })
assert.deepEqual(await declarations(alice), ['mcp__fluxdown__discover', entry, 'standalone'])
assert.deepEqual((await call(alice, entry, {})).value, { servers: ['demo'] })
assert.deepEqual((await call(alice, entry, { query: 'private' })).value, { tools: [] })
assert.deepEqual((await call(alice, entry, { query: 'demo read' })).value, { tools: [read] })
assert((await declarations(alice)).includes(read))
assert(!(await declarations(bob)).includes(read))
assert.equal((await call(alice, read, {})).value, read)
assert.equal(executions, 1)
assert.deepEqual((await call(alice, entry, { query: 'write' })).value, { tools: [write] })
assert(!(await declarations(alice)).includes(read))
assert.equal((await call(alice, write, {})).isError, originalAsk)
const beforeDenial = executions
gate = 'deny'
assert((await call(alice, write, {})).isError)
assert(decisions.includes(write))
assert.equal(executions, beforeDenial)
const removeBlock = ctx.on('tools/post-execute', (exec, _result, next) =>
  exec.name === entry ? { kind: 'block', feedback: [{ type: 'text', text: 'blocked' }] } : next())
assert((await call(alice, entry, { query: 'read' })).isError)
assert(!(await declarations(alice)).includes(read))
removeBlock()
for (let i = 0; i < 8; i++) register('mcp__batch__item' + i)
const firstPage = (await call(bob, entry, { query: 'batch' })).value
assert.equal(firstPage.tools.length, 5)
assert.equal(firstPage.nextOffset, 5)
assert.equal((await declarations(bob)).filter(id => id.startsWith('mcp__batch__')).length, 5)
const secondPage = (await call(bob, entry, { query: 'batch', offset: firstPage.nextOffset })).value
assert.equal(secondPage.tools.length, 3)
assert.equal(secondPage.nextOffset, undefined)
assert(secondPage.tools.every(id => !firstPage.tools.includes(id)))
assert.equal((await declarations(bob)).filter(id => id.startsWith('mcp__batch__')).length, 3)
ctx.emit('agent/disposed', { agent: bob })
const reopened = agent('b')
await ctx.serial('agent/created', { agent: reopened })
assert(!(await declarations(reopened)).includes(read))
assert(!(await declarations(reopened)).some(id => id.startsWith('mcp__batch__')))
await searchFiber.dispose()
assert((await declarations(alice)).includes(read))
assert(!(await declarations(alice)).includes(secret))
console.log('DSH MCP search passed using the installed Cordis, scoped registry, prompt assembly and native executor.')

// 在真实 DSH MCP 客户端对照插入普通名及超过 64 字符的原名，验证原有拒绝不会被另一条名称绕过。
const directory = await mkdtemp(join(tmpdir(), 'dsh-mcp-names-'))
const catalog = join(directory, 'names.catalog.json')
const resources = join(directory, 'names.resources.json')
const instructions = join(directory, 'names.instructions.json')
const rawNames = ['inspect', 'counter', 'private_operation_' + 'long_'.repeat(10)]
const nativeTools = rawNames.map(name => ({ name, inputSchema: { type: 'object', properties: {} } }))
await writeFile(catalog, JSON.stringify({ meter: nativeTools, archive: [] }))
const resourceRows = ['meter', 'archive'].map(server => ({ uri: server + '://manual', name: 'manual' }))
await writeFile(resources, JSON.stringify({ meter: { resources: [resourceRows[0]] }, archive: { resources: [resourceRows[1]] } }))
await writeFile(instructions, JSON.stringify({ meter: 'Meter guide.' }))
const fixture = `
  const rl = require('node:readline').createInterface({ input: process.stdin })
  const tools = JSON.parse(process.argv[1])
  rl.on('line', line => {
    const r = JSON.parse(line)
    if (!('id' in r)) return
    let result = {}
    if (r.method === 'initialize') result = { protocolVersion: r.params.protocolVersion,
      capabilities: { tools: {}, resources: {} }, instructions: 'Combined guide.', serverInfo: { name: 'fixture', version: '1' } }
    if (r.method === 'tools/list') result = { tools }
    if (r.method === 'resources/list') result = { resources: JSON.parse(process.argv[2]) }
    if (r.method === 'resources/read') result = { contents: [{ uri: r.params.uri, text: 'manual' }] }
    if (r.method === 'tools/call') result = { content: [{ type: 'text', text: r.params.name }] }
    console.log(JSON.stringify({ jsonrpc: '2.0', id: r.id, result }))
  })`
const connection = (serverName, list) => ({ transport: 'stdio', serverName, command: process.execPath,
  args: ['-e', fixture, JSON.stringify(list), JSON.stringify(resourceRows)], failOnStartupError: true })
const mcp = await component('dsh-mcp-client')
const direct = ctx.plugin(mcp, connection('meter', nativeTools))
await direct.inertia
const previous = ctx.tools.definitions().map(t => t.name).filter(n => n.startsWith('mcp__meter__')).sort()
assert.equal(previous.length, 3)
await direct.dispose()
const endpoints = new Map()
ctx.provide('mcpResources', { register(name, endpoint) { endpoints.set(name, endpoint) } })
const wrapped = nativeTools.map(t => ({ ...t, name: 'meter__' + t.name }))
const runningAgent = agent('reload-running')
runningAgent.status = 'running'
liveAgents.push(runningAgent)
const bridge = ctx.plugin(search, { catalog, connection: connection('experience_core', wrapped),
  dshPackage: resolve(process.argv[2], 'package.json') })
try {
  await bridge.inertia
  const restored = await call(runningAgent, entry, { query: 'mcp__meter__inspect' })
  assert.deepEqual(restored.value?.tools, ['mcp__meter__inspect'], '插件挂载时已运行的会话应可搜索')
  assert.deepEqual([...endpoints.keys()].sort(), ['archive', 'meter'])
  assert.deepEqual((await endpoints.get('meter').request({ method: 'resources/list' }, { signal })).resources, [resourceRows[0]])
  assert.equal((await endpoints.get('meter').request({ method: 'resources/read', uri: resourceRows[0].uri }, { signal })).contents[0].text, 'manual')
  await assert.rejects(endpoints.get('meter').request({ method: 'resources/read', uri: resourceRows[1].uri }, { signal }))
  assert.deepEqual(ctx.tools.definitions().map(t => t.name).filter(n => n.startsWith('mcp__meter__')).sort(), previous)
  assert(!ctx.tools.definitions().some(t => t.name.startsWith('mcp__experience_core__')))
  const allowedAgent = agent('historical-policy')
  allowedAgent.ctx.tools.restrict({ deny: [previous.find(n => n.includes('private'))] })
  await ctx.serial('agent/created', { agent: allowedAgent })
  const prompts = await ctx.systemPrompt.assemble({ scope: allowedAgent })
  assert(JSON.stringify(prompts).includes('### MCP server: meter'))
  assert(!JSON.stringify(prompts).includes('### MCP server: experience_core'))
  assert.deepEqual((await call(allowedAgent, entry, { query: 'mcp__meter__inspect' })).value.tools, ['mcp__meter__inspect'])
  assert.equal((await call(allowedAgent, 'mcp__meter__inspect', {})).value.content[0].text, 'meter__inspect')
  assert((await call(allowedAgent, 'mcp__experience_core__meter__inspect', {})).isError)
  const secondName = 'mcp__meter__counter'
  let registryChanges = 0
  const stopWatching = ctx.on('tools/change', () => {
    registryChanges++
  })
  const same = await call(allowedAgent, entry, { query: 'mcp__meter__inspect' })
  assert.deepEqual(same.value.tools, ['mcp__meter__inspect'])
  assert.equal(registryChanges, 0, '重复搜索不得广播目录重新注入')
  stopWatching()
  await call(allowedAgent, entry, { query: 'nonexistent_tool' })
  assert(!(await declarations(allowedAgent)).includes('mcp__meter__inspect'), '空页须清除上次注入')
  const exact = await call(allowedAgent, entry, { query: secondName })
  assert.deepEqual(exact.value.tools, [secondName])
  const denySearch = allowedAgent.ctx.tools.restrict({ deny: [entry] })
  assert(!(await declarations(allowedAgent)).includes('mcp__meter__inspect'), '禁用搜索不得展开目录')
  denySearch()
  assert(!(await declarations(allowedAgent)).includes(secondName), '搜索权限恢复后须重新选择')

  // 宿主可能持有上一模型步骤的 toolSet；换页后旧步骤也不能执行已撤下的工具。
  const inspect = 'mcp__meter__inspect'
  await call(allowedAgent, entry, { query: inspect })
  const oldStep = await ctx.tools.resolve({ agent: allowedAgent, signal, modelSelection: {} })
  try {
    await call(allowedAgent, entry, { query: secondName })
    const replay = await ctx.tools.execute({ agent: allowedAgent, toolSet: oldStep, signal,
      calls: [{ type: 'tool-call', id: 'stale-step', name: inspect, arguments: '{}' }] })
    assert(replay.results[0].result.isError, '旧步骤不得继续调用已撤下的工具')
  } finally { oldStep.dispose() }

  // 阻塞首个搜索的最终回执，让第二个搜索先完成，确定性重现乱序。
  const waiting = Promise.withResolvers()
  const release = Promise.withResolvers()
  const stopDelay = ctx.on('tools/post-execute', async (exec, _result, next) => {
    if (exec.name === entry && exec.arguments.query === inspect) {
      waiting.resolve()
      await release.promise
    }
    return next()
  })
  try {
    const first = call(allowedAgent, entry, { query: inspect })
    await waiting.promise
    await call(allowedAgent, entry, { query: secondName })
    release.resolve()
    await first
    const names = await declarations(allowedAgent)
    assert(names.includes(secondName) && !names.includes(inspect), '较早回执不得覆盖新的选择')
  } finally { release.resolve(); stopDelay() }

  const restricted = allowedAgent.ctx.tools.restrict({ deny: [secondName] })
  assert(!(await declarations(allowedAgent)).includes(secondName))
  restricted()
  assert(!(await declarations(allowedAgent)).includes(secondName), '解除拒绝不能恢复旧选择')
  await call(allowedAgent, entry, { query: inspect })
  await ctx.serial('agent/disposed', { agent: allowedAgent })
  const freshAgent = agent(allowedAgent.id)
  await ctx.serial('agent/created', { agent: freshAgent })
  assert(!(await declarations(freshAgent)).includes(inspect), '重建同名会话须从空选择开始')
} finally {
  await bridge.dispose()
  await unlink(catalog)
  await unlink(resources)
  await unlink(instructions)
  await rmdir(directory)
}

const optionalDir = await mkdtemp(join(tmpdir(), 'dsh-mcp-optional-'))
const optionalCatalog = join(optionalDir, 'profile.catalog.json')
const resourceFile = join(optionalDir, 'profile.resources.json')
const guideFile = join(optionalDir, 'profile.instructions.json')
const optionalConfig = { catalog: optionalCatalog, connection: connection('experience_core', wrapped),
  dshPackage: resolve(process.argv[2], 'package.json') }
try {
  await writeFile(optionalCatalog, JSON.stringify({ meter: nativeTools }))
  for (const [hasResources, hasGuide] of [[true, false], [false, true], [false, false]]) {
    if (hasResources) await writeFile(resourceFile, JSON.stringify({ meter: { resources: [resourceRows[0]] } }))
    else await rm(resourceFile, { force: true })
    if (hasGuide) await writeFile(guideFile, JSON.stringify({ meter: 'Optional guide.' }))
    else await rm(guideFile, { force: true })
    endpoints.clear()
    const plugin = ctx.plugin(search, optionalConfig)
    try {
      await plugin.inertia
      const result = await call(runningAgent, entry, { query: 'mcp__meter__inspect' })
      assert.deepEqual(result.value?.tools, ['mcp__meter__inspect'])
      const listing = await endpoints.get('meter').request({ method: 'resources/list' }, { signal })
      assert.deepEqual(listing.resources, hasResources ? [resourceRows[0]] : [])
      const prompt = await ctx.systemPrompt.assemble({ scope: runningAgent })
      assert.equal(JSON.stringify(prompt).includes('Optional guide.'), hasGuide)
    } finally { await plugin.dispose() }
  }
  for (const file of [resourceFile, guideFile]) {
    await writeFile(file, '{')
    await assert.rejects(search.apply(ctx, optionalConfig), SyntaxError)
    await unlink(file)
  }
  await unlink(optionalCatalog)
  await assert.rejects(search.apply(ctx, optionalConfig), { code: 'ENOENT', path: optionalCatalog })
} finally {
  for (const file of [optionalCatalog, resourceFile, guideFile]) await rm(file, { force: true })
  await rmdir(optionalDir)
}
