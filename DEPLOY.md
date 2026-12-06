# 汇意楼 · 等待间隙助手（全栈版） · CloudBase 部署说明

本包 = **huiyilou 静态前端**（index.html 单文件版，`STATIC_MODE=false`）
+ **等待间隙 v2 Python 后端**（FastAPI + companion_http + planner）
+ **feed.py 帖子推荐后端**（新增 `POST /api/feed` 路由）

Python 3.11 + FastAPI + uvicorn，部署到腾讯云开发 CloudBase 云托管。

## 一、部署前准备

1. CloudBase 环境（已有，环境 ID 如 `fat-chinchilla-xxxx`）。
2. 知乎数据开放平台 **Access Secret**（即 `ZHIHU_ACCESS_SECRET`）。

## 二、配置密钥

`ZHIHU_ACCESS_SECRET` 不在包内，部署时通过云平台环境变量注入：

- **控制台**：云托管 → 新建服务 → 环境变量 → 新增 `ZHIHU_ACCESS_SECRET`，值为你的 Secret。
- **CLI**：`export ZHIHU_ACCESS_SECRET=你的Secret` 后再部署，`cloudbaserc.json` 里的 `{{env.ZHIHU_ACCESS_SECRET}}` 会自动替换。

可选变量（有默认值，一般不用配）：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `ZHIHU_OPENAPI_BASE_URL` | `https://developer.zhihu.com` | 知乎开放平台地址 |
| `COMPANION_CACHE_TTL` | `1800` | 缓存 TTL（秒） |

## 三、部署（控制台网页，与上次相同）

1. 云托管 → 新建服务 → 本地代码上传，选本 ZIP。
2. 服务名称：`huiyilou-wait`（或自定义，小写字母+连字符）。
3. **端口映射：访问端口 80，服务端口 9000**（务必 9000）。
4. 构建设置：Dockerfile 文件「有」，名称 `Dockerfile`，目标目录留空。
5. 环境变量确认 `ZHIHU_ACCESS_SECRET` 已填。
6. 部署，等状态「正常」。

## 四、验证

拿到默认域名后依次测：

| 请求 | 期望 |
|---|---|
| `GET /` | 200，汇意楼页面（3.8 MB，加载稍慢属正常） |
| `GET /api/health` | `{"ok":true,"secret_configured":true}` |
| `POST /api/feed` body `{"minutes_left":20}` | `ok:true`，返回 2 条具体帖子 |
| `POST /api/companion` body `{"utterance":"有点无聊","minutes_left":30}` | `ok:true` |

前端右栏「读点轻松的」出具体帖子 = feed 链路工作正常；
接口失败时前端自动降级为选题入口，不白屏。

## 五、本次改动披露（相对作者原包）

| 改动 | 原因 |
|---|---|
| `feed.py.backend` → `feed.py` | 启用后端（作者因本机拦截未能实测，本次已实测通过） |
| 新增 `POST /api/feed` 路由（main.py） | 前端契约：`{minutes_left, state, seed, exclude}` |
| 前端 `STATIC_MODE = true → false` | 启用后端出具体帖子 |
| 合入 v2 后端（main.py/companion_http.py 等） | feed.py 的依赖（call_search 等）在此模块 |
| 保留旧 static/ 资源（points.js/shots 等） | 后端 planner 依赖 |

## 六、feed.py 实测结论（2026-12-04）

- 三档真实调用成功：glance(5min)→1 条、short(20min)→2 条、mid(40min)→3 条，条数精准。
- `preachy_dropped=0` **不是过滤失效**：检索词池全为冷知识类，召回中本无说教内容。
- 过滤器单元测试：6 条说教标题全部拦截、3 条轻松条目全部放行（9/9）。
- 实战验证：用易召回说教的检索词「碎片时间 提升自己 变优秀」搜索 8 条，挡掉 2 条（`preachy_dropped=2`）。
- 结论：**说教过滤生效**。

## 七、路由一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 汇意楼前端（单文件） |
| POST | `/api/companion` | 陪聊一轮 |
| POST | `/api/feed` | 帖子推荐（具体帖子） |
| POST | `/api/plan` | 点位方案 |
| GET | `/api/points` / `/api/point/{id}` | 点位数据 |
| GET | `/api/quota` | 额度自检（脱敏） |
| GET | `/api/health` | 健康检查 |
