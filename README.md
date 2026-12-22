# scout-gate

一群 AI agent 共用一个登录好的浏览器时，让它们排队；谁撞上验证码、掉登录或限流，整个站先停下来等人。

[English](#english)

## 它解决什么

你开着几个 Claude Code、Codex 会话，它们都会去碰同一个登录好的网站。每个会话各管各的，就会出这些事：

- 两个会话同时操作一个标签，互相踩。
- 一个会话撞上验证码，另外几个不知道，接着撞。
- agent 图顺手，直接去开你日常用的浏览器。

scout-gate 是一个命令行小工具加一个 Docker 里的 Chrome。所有要用浏览器的命令都从闸门过：

| 做什么 | 怎么做 |
|---|---|
| 排队 | 同一个站一次只跑一条，前后隔几秒；浏览器默认独占，只读命令可以和别的站并行 |
| 停站 | 命令输出里出现 `VERIFY_CHALLENGE`、`LOGIN_REQUIRED` 这类失败码，整站停下，排在后面的命令直接退回 |
| 等人 | 人打开网页里的浏览器画面，登录或过验证，再手动解除 |
| 让位 | 长下载可以先把浏览器、再把站点让出来，不堵后面的命令 |
| 说清下一步 | 失败时给 agent 一行 JSON：什么问题、能不能重试、接下来做什么 |

## 安装

需要 Python 3.11+、macOS 或 Linux。容器浏览器另需 Docker。

```bash
git clone https://github.com/rayw-lab/scout-gate
cd scout-gate
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
docker compose -f browser/docker-compose.yml up -d
```

浏览器画面在 http://127.0.0.1:16090/vnc.html?resize=scale ，需要登录的网站在这里登录一次。打开时要密码，第一次启动自动生成：

```bash
docker exec scout-gate-browser cat /data/user-data/.vnc-password
```

第一次构建要下载 Chromium，会慢一些。

## 用起来

```bash
# 从闸门读一个公开页面
scout-gate run --site example -- python3 examples/read_page.py https://example.com

# 模拟撞上验证码（不联网），再跑一次会被直接退回
scout-gate run --site example -- python3 examples/fake_wall.py
scout-gate run --site example -- python3 examples/read_page.py https://example.com

# 看停站和最近的调用；人处理完再解除
scout-gate status
scout-gate reset example
```

`run` 后面可以是任何命令，不限语言。常用参数：

- `--mode exclusive`（默认）独占浏览器；`shared` 可以和别的站并行；`site` 不碰浏览器，只在同站排队。
- `--max-wait 60` 最多排 60 秒，排不到就退回。

让 agent 学会用它：

```bash
cp -r skills/scout-gate ~/.claude/skills/   # Claude Code
cp -r skills/scout-gate ~/.codex/skills/    # Codex
```

## 接上你自己的脚本

脚本和闸门之间只有三个约定：

1. 失败时打印一行 JSON，带 `error_code`，并以非零退出，例如 `{"ok": false, "error_code": "LOGIN_REQUIRED"}`。只认 `error_code`、`failure_code`、`reason_code` 这几个字段，网页正文里出现同样的词不会误停。
2. 不再需要浏览器时，单独打印一行 `SCOUT_GATE_RELEASE`。
3. 对这个站的请求全部发完时，单独打印一行 `SCOUT_GATE_RELEASE_SITE`。

闸门认不出你没有报出来的问题。验证页被脚本当成“没加载好”，它就不会停站，所以判断验证页要写仔细。

## 配置

```bash
mkdir -p ~/.config/scout-gate
cp scout_gate/default.toml ~/.config/scout-gate/config.toml
```

示例脚本默认连 `http://127.0.0.1:19334`，换别的浏览器用环境变量 `SCOUT_GATE_CDP`。

有些域名要走指定的 DNS，就改 `browser/dns-split/split.conf`，再叠加一份配置启动：

```bash
docker compose -f browser/docker-compose.yml -f browser/docker-compose.dns-split.yml up -d --build
```

配置文件里每个站一段，写间隔、停多久、哪些失败码要停站。没登记的站名会被拒绝。状态和日志在 `~/.scout-gate`，日志只记程序名，不记参数。

| 退出码 | 意思 |
|---|---|
| 子命令的退出码 | 命令跑过，原样返回 |
| 75 | 没有执行（停站、排队超时），或者状态写不进去 |
| 124 | 占用浏览器超过上限，被结束 |
| 2 | 参数、配置或站名有问题 |

## 它不做什么

- 不带任何平台的采集或发布代码。
- 不隐藏自动化特征，不替你过验证码。
- 保证不了账号不受限制。用它之前，先看目标网站允许什么。
- 闸门只管从它这里走的命令，拦不住绕开它的 agent。

## 安全

容器浏览器里是你的真实登录。两个端口都只绑在 `127.0.0.1`，不要改成 `0.0.0.0`，也不要转发到公网。画面有密码，给脚本用的调试端口（19334）没有，本机上能连到它的程序都能用你的登录。容器里的 Chromium 以 root 运行，关掉了自带沙箱，别拿它随便逛不信任的网站。

## 来历

我自己有一套给 agent 用的内部工具，2026 年 10 月 8 日起所有浏览器调用都走一道闸，到 12 月 22 日记了 2.5 万次调用、42 次停站。这个仓库是照那道闸的行为重写的精简版，去掉了平台代码，规则改成配置。那些数字属于内部版，这个版本还很新。

## 开发

```bash
python3 -m unittest discover -s tests -v
```

## English

scout-gate puts one gate in front of a logged-in browser shared by several AI agents. Commands for the same site run one at a time with a pause in between. When a command reports a verification wall, a lost login or a rate limit, the whole site stops and queued commands are turned away until a human fixes it and runs `scout-gate reset <site>`. It ships with a Dockerized Chromium you can watch and log in to through noVNC. Standard-library Python, no platform-specific scraping or posting code, no stealth. Your script reports failures as one JSON line with an `error_code`; everything else is configuration.

## License

MIT
