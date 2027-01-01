# deployvera-status-bot

Telegram 状态机器人，跑在 DeployVera 免费容器上。发 `/status` 查主人的网站和订阅是不是在线。

## 命令

- `/start` — 介绍（同时弹出底部常驻按键）
- `/status` — 查主页、订阅、电视站、小说站、音乐站、游戏中心、简历

## 快捷按键

- 底部常驻按键“📊 查状态”：一点就查，不用打字
- 状态结果下面：“🔄 重新检查”（再查一次）、“🌐 打开主页”（直达 https://jccio.com/）

## 环境变量（在 DeployVera 面板里填）

| 变量 | 说明 |
| --- | --- |
| `BOT_TOKEN` | @BotFather 拿到的机器人 token（必填） |
| `ALLOWED_USER_ID` | 只允许这个 Telegram 用户 ID 用机器人（主人：6302150779） |
| `SUB_URL` | 可选。带鉴权的完整订阅链接，设了就直接查订阅文件是否 200；不设就只探订阅 Worker 根路径（401 也算在线） |
| `PORT` | DeployVera 自动注入，健康检查端口 |

## 说明

- 只做公开 HTTP 检查，不登服务器、不放任何服务器密钥。
- 健康检查端点：`GET /` 返回 `ok`，满足平台要求容器监听端口。
- 部署：DeployVera 面板新建部署，选这个仓库，Dockerfile 方式，端口 8080。
