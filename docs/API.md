# 接口、状态与恢复

所有路由在 paperlens.web.create_app(root) 上注册。仅服务本机。沿用同源检查；非 GET/HEAD 请求需要 GET /api/config 返回的 X-Workspace-Token。在平台设置之外传入模型凭据、重定向模型端点或自定义本地文件路径均非分析 API 的输入。

| 请求 | 输入与作用 |
|---|---|
| POST /api/parse?filename=paper.pdf | 原 PDF 字节、Content-Type: application/pdf。返回原始 PaperBundle 与 history。最多 100 MB。 |
| GET /api/preparations | 上传完成、开始解析、完成或失败的记录及时间；有结果时含 run_id。 |
| GET /api/runs/{run}，POST /api/runs/{run}/revisions | 打开现有论文或使用原校正协议保存。旧修订与图片资产仍由原工作区管理。 |
| POST /api/runs/{run}/analysis | JSON 示例 `{"base_revision":2,"numeric":true,"image":true,"advanced":true}`。确认当前修订后使用。返回 202 和 analysis_id；同一快照、分支、设置与文本配置重复启动会打开同一分析。 |
| GET /api/runs/{run}/analyses | 该论文的持久分析列表及修订。 |
| GET /api/analyses/{aid} | 状态、分支错误、扫描批次页段、候选及已检测任务数量、审核进度。 |
| POST /api/analyses/{aid}/resume | 手动继续未完成检测分支。跳过已完成任务，并读取相同输入的已完成阶段回复。 |
| GET /api/analyses/{aid}/findings | 公共 Finding 列表，保留 native 原始结构。 |
| POST /api/analyses/{aid}/review | `{"finding_ids":["N-…"]}`。空数组合法。整批先校验，仅允许本分析成功执行、来源映射成功且初检 Undetermined 的项。重复选择已完成审核不会再发请求。 |
| GET /api/analyses/{aid}/review | 按项返回运行状态及 完整审核记录、检索、技术障碍、引用目录和最终判定。 |
| GET /api/analyses/{aid}/report | 可在分析中读取。含 findings、scans、image_run、image_export、文本调用与视觉调用账本。检测结束后再次读取可看到新保存的审核意见。 |
| GET /api/analyses/{aid}/evidence/{id} | 从冻结修订解析原始证据、真实页码与归一化 bbox。单格缺坐标时沿用原定位精度。未知编号返回 404。 |
| /api/runs/{run}/image-*，/model-budget | 保留原图像检查、候选、预览、视觉初审、正文补查、人工意见、批处理及导出接口。详见 paperlens/image_routes.py。 |

查询缺少资源返回 404，修订或选审冲突返回 409，参数格式错误返回 422。后台单项错误保存在对应记录，查询分析本身仍可成功。图像审核操作用原协议重新校验当前版本，已过期的版本不能写入当前论文。

## 数据流与证据

两条分支共享源 PDF 哈希、bundle 文件哈希和修订号。数值调度可请求一次补充材料，保留候选原文、来源、未能分发的原因。数值分支以本次调度的全部合法去重任务为输入，保留 V0.6.1 的单表、多表、正文与混合证据，Python 计算与模型从正文读取的值分别标识。计算和原文使用 S1/S2.1.1 的映射；核验来源、决策方法、未解决项和独立投票见原始记录。审核只改变报告的 final_status，初检保留在 original。

图像分支读取相同修订中的原始图片路径；每次通过冻结视图读取时检查内容哈希。原图像模块对同一修订补充子图核对提示的投影视图用于候选和人工记录匹配。手审、模型意见及上下文补查按原有证据匹配机制归并，保留原始 bbox、图内区域、相似度、上下文和审核人。模型的图像意见为辅助建议。PDF bbox 与图内 ROI 采用各自的坐标系。

## 状态、账本和故障

工作目录的 runs/ 使用原有资源存储。analyses/state.sqlite3 使用 SQLite 事务保存运行状态、扫描记录、原始回复、数值结果及图像候选。网页刷新或重新启动同一工作目录后，可从已保存论文的「检测与报告」查看各次分析。状态按论文、分支、检测项、审核项分别表达；零候选、未发现图像匹配、跳过和技术失败的含义各异。等待主动审核不会清除已经完成的检测结果。

一个本地服务进程管理后台线程。服务中断不会自动向模型发请求。明确失败的阶段可以通过手动继续重新尝试，先前失败仍计入账本；已返回且持久化的回复按配置和消息摘要严格复用。发送前占位而无结果的阶段保留“送达未知”，禁止自动重发。用户可查看已经保存的局部结果。图像批处理使用上游预算、缓存及手动恢复机制；上游对未确认送达的视觉请求可能在**用户再次确认后**重发，原尝试继续占预算。

视觉调用统计的范围为同论文同修订，跨分析共享；原图像预算则跨修订累计。文本调用按本分析、Agent、任务和阶段记账。服务未提供的实际模型、费用或用量保持未知。查看某一任务的 calls 可以按 task 和 stage 过滤。外部配置预检失败可能发生于提交前，应结合分支 error 判断。备份时关闭服务后整体复制工作目录（含 SQLite 及其附属文件），保持修订与资产相对路径。当前版本采用本地可信单用户模式。

## 估算费用

如需估算，可将 PAPERLENS_TARIFFS 指向本机价格 JSON。结构为服务商 → 实际返回的模型 ID → 含 currency、input、output 和可选 cached_input 的对象。费率单位为每百万 token，使用本地合同或账单约定的币种及价格。视觉服务商标识为 dashscope-compatible。缺少对应定价、实际模型或必要 token 明细时保留 null。CLI 和离线回复不套用 API 单价。账本中的估算只针对有可用量的请求，不代表整份账单。
