# PaperLens · 论文数值与图像异常检测

PaperLens 在本地解析 PDF，支持人工校正、数值核验、图像比对与证据定位。主要代码在 [paperlens/](paperlens/)，分支入口见 [branches.py](paperlens/branches.py)。首次运行请先完成[环境安装](#环境安装)。

## 本机直接使用

双击 `启动.cmd`，或在当前目录打开 PowerShell。

```powershell
python .\start_paperlens.py
```

看到启动成功后打开 http://127.0.0.1:8000/ 。已在另一个端口运行旧服务时，请核对浏览器地址。8000 被占用可运行 `python .\start_paperlens.py --port 8002`，再打开 http://127.0.0.1:8002/ 。按 Ctrl+C 停止服务。

首次启动时论文列表为空，请上传 PDF。请勿让两个服务同时写入同一工作区。

- 角色配置文件在 `workspace/agents.local.json`，可公开的样例在 [config/agents.example.json](config/agents.example.json)。使用下方安装命令复制模板后，按需在本机填写密钥，切勿提交该文件。`dispatch` 是调度，`numeric` 是初检，`review` 是二审，`image` 是可选视觉复核。
- 角色填入的 Key 优先。留空时，预设平台可能读取本进程继承的环境变量或本工作区 `.env`，不能据此认为已经禁用真实请求。修改配置后重启。只使用已授权的平台和模型。
- 真实数值检测、数值二审和确认外发的视觉复核可能消耗模型额度。PDF 解析、已有报告浏览、人工修订和本地图像比对可离线执行。

## 课堂演示，不调真实模型

```powershell
.\.venv\Scripts\python.exe -m examples.offline_platform --root .\offline-workspace --port 8001
```

打开 http://127.0.0.1:8001/ ，上传刚生成的 `offline-workspace/teaching-example.pdf`，核对原页并保存确认，在「检测与报告」启动检测。该模式使用模拟文本回复，保留真实本地 PDF 解析、Python 计算和图像比对，禁用视觉外发。详见 [报告说明](docs/统一报告说明.md)。 预设回复只适用于示例论文，不能用于评价真实论文的检测效果。

## 环境安装

建议在 Windows 上使用 64 位 Python 3.13。在项目根目录打开 PowerShell，依次运行以下命令。安装依赖需要联网或本地安装包。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-test.txt
New-Item -ItemType Directory -Force .\workspace | Out-Null
if (!(Test-Path -LiteralPath .\workspace\agents.local.json)) {
    Copy-Item -LiteralPath .\config\agents.example.json -Destination .\workspace\agents.local.json
}
python .\start_paperlens.py
```

只运行正式服务可安装 `requirements.txt`。前端由 FastAPI 直接提供，运行网页无需 Node。下面第二条前端测试命令需要安装 Node.js。

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests
node --test tests/region-geometry.test.cjs tests/review-drafts.test.cjs
```

## 想看哪部分？

| 问题 | 打开 |
|---|---|
| 在网页上怎样操作 | [Windows 端到端验收](docs/Windows端到端验收.md) |
| 接口、任务恢复与费用 | [API 说明](docs/API.md) |
| 想看每个角色的提示词 | [调度](paperlens/dispatch/messages.py)、[初检](paperlens/numeric/messages.py)、[审核](paperlens/review/messages.py) |
