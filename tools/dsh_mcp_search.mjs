/** DSH 0.2.x Cordis plugin. Keep native MCP names, approval and transport. */
import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'

export const name = 'experience-core-mcp-search'
export const inject = ['agents', 'tools']

const searchName = 'search_mcp_tools'
const maxResults = 5
const serverOf = name => /^mcp__(.+?)__/.exec(name)?.[1]
const managed = name => Boolean(serverOf(name)) && !name.startsWith('mcp__fluxdown__')

// DSH 0.2 的公开名对超长或含特殊字符的工具包含身份摘要。用相同规则查回旧权限键。
function publicName(server, rawName) {
  const joined = `mcp__${server}__${rawName}`
  const normalized = joined.replace(/[^a-zA-Z0-9_-]/g, '_')
  if (normalized === joined && joined.length <= 64) return joined
  const hash = createHash('sha256').update(server + '\0' + rawName).digest('hex').slice(0, 12)
  return normalized.slice(0, 51) + '_' + hash
}

// DSH 的资源授权以服务名为键。核心连接返回多个服务的公开目录，交给原宿主前须恢复归属。
function resourceView(endpoint, metadata = {}) {
  const uris = new Set((metadata.resources ?? []).map(item => item.uri))
  return { async request(request, exec) {
    if (request.method === 'resources/read' && !uris.has(request.uri))
      throw new Error('Resource is outside this MCP server.')
    const result = await endpoint.request(request, exec)
    if (request.method === 'resources/list') return { ...result, resources: result.resources.filter(item => uris.has(item.uri)) }
    return result
  } }
}

async function readOptionalMetadata(path) {
  try {
    return JSON.parse(await readFile(path, 'utf8'))
  } catch (error) {
    if (error.code === 'ENOENT') return {}
    throw error
  }
}

async function mountCore(ctx, config, register) {
  const { catalog, connection, dshPackage } = config
  if (connection.serverName !== 'experience_core') throw new Error('Unexpected core namespace.')
  const names = new Map()
  const destinations = new Set()
  if (!catalog.endsWith('.catalog.json')) throw new Error('Expected a profile .catalog.json file.')
  const base = catalog.slice(0, -'.catalog.json'.length)
  const [entries, resources, instructions] = await Promise.all([
    readFile(catalog, 'utf8').then(JSON.parse),
    readOptionalMetadata(base + '.resources.json'),
    readOptionalMetadata(base + '.instructions.json'),
  ])
  const servers = Object.keys(entries)
  for (const [server, tools] of Object.entries(entries)) {
    for (const { name } of tools) {
      const source = publicName(connection.serverName, server + '__' + name)
      const target = publicName(server, name)
      if (names.has(source) || destinations.has(target)) throw new Error('Duplicate MCP tool identity.')
      names.set(source, target)
      destinations.add(target)
    }
  }
  // 只有该客户端的私有注册入口能看到中继名。整个宿主从一开始只注册历史工具名。
  const scoped = ctx.extend({
    tools: { register(definition) {
      const name = names.get(definition.name)
      if (!name) throw new Error('Core advertised a tool outside the DSH profile catalog.')
      return register({ ...definition, name })
    } },
    inject(services, callback) {
      return ctx.inject(services, inner => {
        if (services.length === 1 && services[0] === 'mcpResources') {
          return callback(inner.extend({ mcpResources: { register(_name, endpoint) {
            for (const server of servers) inner.mcpResources.register(server, resourceView(endpoint, resources[server]))
          } } }))
        }
        if (services.length === 1 && services[0] === 'systemPrompt') {
          return callback(inner.extend({ systemPrompt: {
            getSectionOrder: key => inner.systemPrompt.getSectionOrder(key),
            section(section) {
              for (const server of servers) {
                const guide = instructions[server]?.trimEnd()
                inner.systemPrompt.section({ ...section, name: 'mcp:' + server,
                  text: () => guide && section.text() ? '### MCP server: ' + server + '\n\n' + guide : '' })
              }
            },
          } }))
        }
        return callback(inner)
      })
    },
  })
  const modulePath = createRequire(dshPackage).resolve('@deepseek-ai/dsh-mcp-client')
  const client = await import(pathToFileURL(modulePath))
  await client.apply(scoped, client.Config(connection))
}

export async function apply(ctx, config = {}) {
  const sessions = new Map()
  const coreDefinitions = new WeakSet()
  let updating = false

  // Each mask belongs to one live agent. Removing ours always leaves host policy in force.
  function update(action) {
    const previous = updating
    updating = true
    try { return action() } finally { updating = previous }
  }

  function mask(agent, state, hidden) {
    if (hidden.length === state.hidden.length && hidden.every((id, i) => id === state.hidden[i])) return
    const previous = state.release
    state.release = hidden.length ? agent.ctx.tools.restrict({ deny: hidden }) : undefined
    state.hidden = hidden
    previous?.()
  }

  function maskUnselected(agent, state) {
    const hidden = ctx.tools.definitions().filter(tool => managed(tool.name) && !state.selected.has(tool))
    mask(agent, state, hidden.map(tool => tool.name).sort())
  }

  function refresh(agent, state) {
    if (ctx.tools.executable(searchName, agent) !== search) {
      state.selected.clear()
      state.pending = undefined
    }
    const visible = new Set(ctx.tools.definitions(agent))
    for (const tool of state.selected) {
      if (!visible.has(tool)) state.selected.delete(tool)
    }
    if (state.pending) state.pending.tools = state.pending.tools.filter(tool => visible.has(tool))
    // 老式直连插件只能安装 scope restriction。核心入口用 DSH 每步原生 when 条件。
    if (!config.connection) maskUnselected(agent, state)
  }

  function attach(agent) {
    if (sessions.has(agent)) return
    const state = { selected: new Set(), hidden: [], release: undefined }
    sessions.set(agent, state)
    update(() => refresh(agent, state))
  }

  function detach(agent) {
    const state = sessions.get(agent)
    sessions.delete(agent)
    update(() => state?.release?.())
  }

  function candidates(agent, state) {
    if (config.connection) return ctx.tools.definitions(agent).filter(tool => coreDefinitions.has(tool))
    if (!state.candidates) {
      mask(agent, state, [])
      try {
        state.candidates = ctx.tools.definitions(agent).filter(tool => managed(tool.name)
          && ctx.tools.executable(tool.name, agent) === tool && ctx.tools.get(tool.name) === tool)
      } finally {
        // 查完旧式直连目录就按原选择恢复隐藏；候选项不能取得执行权限。
        maskUnselected(agent, state)
      }
    }
    return state.candidates
  }

  const search = {
    name: searchName,
    description: '发现本会话可用的 MCP 工具。空参数列出服务。按服务名、英文动作或完整原名搜索，用 nextOffset 继续翻页。下一步可按原名调用当前页的工具，每页最多 5 项。',
    parameters: { type: 'object', additionalProperties: false, properties: {
      query: { type: 'string' }, offset: { type: 'integer', minimum: 0 },
    } },
    output: { schema: { type: 'object', properties: {
      servers: { type: 'array', items: { type: 'string' } },
      tools: { type: 'array', items: { type: 'string' } },
      nextOffset: { type: 'integer' },
    } }, render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }] },
    async execute(args, exec) {
      const agent = exec.agent
      const state = sessions.get(agent)
      if (!state) throw new Error('MCP search requires an active DSH agent.')
      const term = (args.query ?? '').trim().toLowerCase()
      const offset = args.offset ?? 0
      if (!Number.isSafeInteger(offset) || offset < 0) throw new Error('offset must be a nonnegative integer')
      return update(() => {
        const permitted = candidates(agent, state)
        // 只有这个会话最后开始的搜索可以更新下一步工具页。
        state.pending = { token: exec.token, tools: [] }
        if (!term) return { servers: [...new Set(permitted.map(tool => serverOf(tool.name)))].sort() }
        const words = term.split(/\s+/)
        const matches = []
        for (const tool of permitted) {
          const id = tool.name.toLowerCase()
          const searchable = id + ' ' + (tool.description ?? '').toLowerCase()
          if (!words.every(word => searchable.includes(word))) continue
          const rank = id === term || id.endsWith('__' + term) ? 0 : words.every(word => id.includes(word)) ? 1 : 2
          matches.push({ tool, rank })
        }
        matches.sort((a, b) => a.rank - b.rank || a.tool.name.localeCompare(b.tool.name))
        state.pending.tools = matches.slice(offset, offset + maxResults).map(match => match.tool)
        const tools = state.pending.tools.map(tool => tool.name)
        return offset + maxResults < matches.length ? { tools, nextOffset: offset + maxResults } : { tools }
      })
    },
  }

  if (config.connection) {
    await mountCore(ctx, config, tool => {
      if (!managed(tool.name)) return ctx.tools.register(tool)
      coreDefinitions.add(tool)
      return ctx.tools.register(tool, { when: ({ agent }) => sessions.get(agent)?.selected.has(tool) === true })
    })
    // 一个已准备好的旧步骤也必须服从最新选择。DSH 在原有审批之后检查 guard。
    ctx.tools.guard(exec => {
      const tool = ctx.tools.get(exec.name, exec.agent)
      if (coreDefinitions.has(tool) && !sessions.get(exec.agent)?.selected.has(tool))
        return '请在当前会话重新搜索并选择此 MCP 工具。'
    })
  }
  ctx.tools.register(search)
  ctx.on('tools/result', (exec, result) => {
    const state = sessions.get(exec.agent)
    if (!state?.pending || state.pending.token !== exec.token) return
    const proposed = state.pending.tools
    state.pending = undefined
    if (exec.name !== searchName || result.isError || exec.signal.aborted
        || ctx.tools.executable(searchName, exec.agent) !== search) return
    const matched = result.value?.tools ?? []
    if (!Array.isArray(matched)) return
    if (result.value?.tools === undefined && !Array.isArray(result.value?.servers)) return
    const current = new Set(update(() => candidates(exec.agent, state)))
    const selected = proposed.filter(tool => matched.includes(tool.name) && current.has(tool))
    if (selected.length === state.selected.size && selected.every(tool => state.selected.has(tool))) return
    state.selected = new Set(selected)
    if (!config.connection) update(() => maskUnselected(exec.agent, state))
  })
  ctx.on('tools/change', () => {
    if (!updating) update(() => {
      for (const [agent, state] of sessions) {
        state.candidates = undefined
        refresh(agent, state)
      }
    })
  })
  ctx.on('agent/created', ({ agent }) => { attach(agent) })
  ctx.on('agent/disposed', ({ agent }) => { detach(agent) })
  ctx.on('agent/status', ({ agent, status }) => { if (status === 'idle') attach(agent) })
  ctx.effect(() => () => { for (const agent of sessions.keys()) detach(agent) })
  for (const agent of ctx.agents.list()) attach(agent)
}
