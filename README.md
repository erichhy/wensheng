# 文声 · 读一篇文章，生成一段跟着它情绪走的音乐

把一篇文章贴进去，它会逐段读懂表层情绪与潜台词，画出情绪曲线，并在浏览器里**实时合成一段可听的配乐**——配器、速度、力度跟着文章的起伏走。

纯本地运行：一个 Python 单文件服务 + 一个 HTML 单文件前端，零第三方依赖，Key 不进代码、不上传。

## 能做什么

- **多层文本解读**：把文章切成 4–14 段，每段给出表层（发生了什么）、潜层（潜台词）、叙事功能（铺垫/推进/转折/高潮/余韵）、意象与通感
- **情绪曲线**：每段的明暗（valence）与强度（arousal），叠加并存情绪（如"笑着哭"的对位），可视化整篇情绪弧线
- **配器自动判断**：从钢琴、吉他、弦乐、律动电子、民乐（古筝/笛/琵琶/二胡）、轻快日常（尤克里里/扫弦/马林巴/拍手/沙锤）六套模板里按场景与题材自动选择，并说明理由
- **浏览器实时合成**：纯 Web Audio 合成，点 ▶ 即响，不需要下载音频文件；每段配器、调式、混响各不相同
- **追问**：针对整体或某一段继续提问，比如"为什么这段选了钢琴"
- **导出解读报告**：把分段解读与情绪曲线导出成图片/文本
- **可选 · Suno 成品 mp3**：把总描述词发给 Suno 生成整首成品（第三方付费接口，每次约 ¥0.6，需本人确认）
- **本地词典模式**：完全不联网也能用，用内置中文情绪词表跑通完整流程

## 快速开始

需要 Python 3.8+，**不需要 pip install 任何东西**（只用标准库）。

```bash
python sonic_server.py
```

Windows 也可以直接双击 `启动文声.bat`。启动后浏览器会自动打开 <http://127.0.0.1:8766/>。

### 配置 API Key（二选一，也可以都留空）

**方式一：页面上填（推荐）**  
点右上角「API Key 设置」，填入任意兼容 OpenAI 接口格式的大模型 Key（如 DeepSeek、Qwen 等），点「测试连接」。Key 只存在当前浏览器的 localStorage，随请求发给本机服务，不写入项目文件、不上传第三方。

**方式二：环境变量**

```powershell
# Windows PowerShell
$env:QNAI_API_KEY = "sk-你的大模型Key"
$env:SUNO_API_KEY = "sk-你的SunoKey"   # 可选，不用 Suno 生成成品音就不需要
python sonic_server.py
```

```bash
# macOS / Linux
export QNAI_API_KEY="sk-你的大模型Key"
export SUNO_API_KEY="sk-你的SunoKey"   # 可选
python sonic_server.py
```

**什么都不填也能启动**：此时 AI 深度分析与 Suno 不可用，本地词典模式照常工作。

### 可选环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `QNAI_API_KEY` | 空 | 大模型 API Key |
| `QNAI_BASE` | `https://api.qnaigc.com/bypass/openai/v1` | 大模型接口地址（任何 OpenAI 兼容接口均可） |
| `QNAI_MODEL` | `deepseek/deepseek-v4-flash` | 模型名 |
| `QNAI_THINK` | 空 | 设为 `1` 打开 deepseek 思考模式（更慢，单次可达数分钟） |
| `SUNO_API_KEY` | 空 | Suno API Key（仅"生成成品 mp3"需要） |
| `SUNO_BASE` | `https://www.suno-api.io/api` | Suno 接口地址 |
| `SUNO_MODEL` | `suno-v6.1` | Suno 模型 |
| `PORT` | `8766` | 本地服务端口 |

## 演示模式

- 页面右上角「演示模式」：隐藏技术面板和本地词典入口，三个示例变成一键 AI 演示
- 在链接后加 `#demo=1`：进入「自带 Key 演示版」，页面不内置任何 Key，打开即弹窗要求填入使用者自己的 Key，服务端只认请求里带的 Key，不会回退到本机环境变量
- 在链接后加 `#demo=try`（或部署到非 localhost 的静态托管）：进入「在线体验版」，不接后端、不填 Key，情绪分析用内置词典，配乐由 Web Audio 实时合成；AI 深度分析与 Suno 成品需本地运行
- 在线体验：<https://37r46aytc8ol5co8ds2.traesite.cn>

## 目录结构

```
sonic_server.py   本地 HTTP 服务：静态页面 + 大模型/Suno 代理 + 分析缓存 + 情绪数据库
sonic-text.html   全部前端：界面、情绪曲线、Web Audio 实时合成器、本地词典
启动文声.bat       Windows 一键启动
```

运行后会在同目录生成两个文件（已加入 `.gitignore`，不会进仓库）：

- `analyze_cache.json`：分析结果缓存，同一篇文章第二次打开秒出
- `emotion_db.json`：「自我成长」功能采集到的情绪词库，本地词典分析会用到

## 隐私与费用

- 所有服务只监听 `127.0.0.1`，不对局域网/公网开放
- AI 模式下只把文章正文发给**你自己配置**的大模型接口，不存储、不落盘原文
- 合成音乐完全在浏览器本地完成，不产生任何费用
- Suno 生成成品 mp3 走第三方付费接口（约 ¥0.6/次），页面会在点击后弹窗二次确认；不配置 `SUNO_API_KEY` 就不会产生任何费用
- 「AI 配乐词」由大模型生成，存在不确定性；页面上的分段与配器理由仅供参考

## License

MIT
