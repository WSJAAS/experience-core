# C 语言规范与适配性研究

核对日期：2026-09-13。范围：Experience Core 单机首版。本文提供选型证据与候选规范，不改变已确认方案，也不实施语言迁移。

## 结论（工程判断）

C 可以实现本项目，但当前没有证据说明需要用 C 编写整个应用。首版重点是批量文本导入、联网模型处理、知识检索、分支审核和日志；需求规则仍在演进。采用 C 会增加内存生命周期、文本边界、错误清理及接口胶水的维护工作，未必缩短交付时间。模型请求耗时也不会因本地业务逻辑改成 C 而自然减少。

建议先保留 C 作为后续局部优化或原生接口实现的选项。只有测量发现解析、索引或向量计算确为瓶颈，或明确提出部署体积、启动时间、内存上限，才用这些指标比较实现。SQLite 本身提供原生能力，调用它不要求应用整体采用 C。

## 已核实的技术事实

| 主题 | 官方能力与约束 | 对本项目的含义（工程判断） |
| --- | --- | --- |
| Windows 编译 | MSVC 从 VS 2019 16.8 提供 `/std:c17`；需配套 SDK/UCRT，部分可选特性有限制。[Microsoft C 标准支持](https://learn.microsoft.com/en-us/cpp/build/reference/std-specify-language-standard-version?view=msvc-170)、[安装要求](https://learn.microsoft.com/en-us/cpp/overview/install-c17-support?view=msvc-170) | 若选 C，显式固定 C17 和工具链，实际编译验证所需特性；不依赖编译器默认模式。 |
| 存储 | SQLite 提供准备语句、参数绑定、执行与释放的 C API。[接口说明](https://www.sqlite.org/cintro.html) | C 可直接实现可靠存储，但高层语言也能复用 SQLite；这是数据库优势，不是全项目语言结论。 |
| 中文文本 | `sqlite3_bind_text` 接收 UTF-8；长度按字节计；`SQLITE_STATIC` 与 `SQLITE_TRANSIENT` 的生命周期约定不同。[绑定接口](https://www.sqlite.org/c3ref/bind_blob.html) | 内部统一 UTF-8，区分字节数与字符数，明确缓冲区所有权，导入时处理编码错误。 |
| 并发与事务 | SQLite 有三种线程模式，默认 serialized；一个数据库同一时刻只有一个写事务。WAL 允许读写并行，但要求同主机，不能用于网络文件系统。[线程模式](https://www.sqlite.org/threadsafe.html)、[事务](https://www.sqlite.org/lang_transaction.html)、[WAL](https://www.sqlite.org/wal.html) | 控制写入队列、保持事务短；模型调用放在事务外。未来同步应同步应用记录及版本，不共享运行中的 WAL 数据库。 |
| 检索 | FTS5 提供全文检索、Unicode tokenizer、trigram 与自定义 tokenizer；trigram 全文查询短于三个 Unicode 字符时不匹配。[FTS5](https://www.sqlite.org/fts5.html) | 中文短词、无空格文本必须单独验收；关键词检索不能替代语义相似检索，向量生成与检索仍需独立设计。 |
| 联网 | libcurl 提供 C API，支持 HTTPS 和 Windows。[libcurl](https://curl.se/libcurl/) | API 通道可实现；任务取消、响应校验、日志脱敏和 Worker 协议仍需业务实现。 |

独立审核界面、版本分支和冲突规则都可以用 C 编写，但上述原生库没有替项目完成这些功能。是否节省工程量，应比较实际实现与团队维护能力，不能仅凭语言运行速度推断。

## 若选择 C，建议采用的精简规范

以下为项目候选规则，不声明已经达到 CERT 合规：

1. **安全基础**：以 SEI CERT C 的内存、字符串、整数、输入输出和错误处理条目为检查依据；优先覆盖释放后访问、资源泄漏、分配尺寸和字符串终止符。[CERT C](https://wiki.sei.cmu.edu/confluence/display/c)、[内存规则](https://cmu-sei.github.io/secure-coding-standards/sei-cert-c-coding-standard/rules/memory-management-mem/)
2. **接口契约**：文本传递指针加长度，写明所有权及释放函数；检查长度运算溢出、分配失败、文件和数据库返回值。公开接口返回稳定错误码，清理路径统一。此条为基于上述规则的项目化约定。
3. **自动格式化**：提交 `.clang-format`，选 LLVM 等现成风格后少量调整；固定工具版本，通过检查命令执行，而不是人工争论缩进。[ClangFormat 配置](https://clang.llvm.org/docs/ClangFormatStyleOptions.html)
4. **动态检查**：测试构建运行 AddressSanitizer 检查越界、释放后使用等；另用 UndefinedBehaviorSanitizer 检查整数溢出、错误移位等。它们不能证明所有路径安全，平台功能也有差异，需验证实际工具链，不将测试运行库直接当作生产依赖。[ASan](https://clang.llvm.org/docs/AddressSanitizer.html)、[UBSan](https://clang.llvm.org/docs/UndefinedBehaviorSanitizer.html)
5. **业务契约**：数据库用参数绑定；审核合并校验预期版本；重复导入保持幂等；知识修改和审计事件保持事务一致。网络等待不占写事务，失败暂停项目。此条来自本项目已确认需求，不是 C 标准要求。

## 选型前需要的证据

本次没有运行性能测试，也未验证本机 C 工具链或引入依赖。后续若要比较语言，使用同一组中文长文本、重复导入、冲突审核和故障恢复案例，测量实现复杂度、内存、延迟、打包及维护成本；全量真实记忆冒烟仍遵守“首版完成后执行”的约定。
