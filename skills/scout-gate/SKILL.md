---
name: scout-gate
description: 通过 scout-gate 使用共用的登录浏览器。凡是要打开、读取或操作需要登录的网站，或者有多个 agent 会话可能同时碰同一个网站时使用。Use before any command that touches a shared, logged-in browser.
---

# 从闸门里用共用浏览器

这台机器上的 agent 共用一个登录好的容器浏览器。每条会碰到它的命令都要从 `scout-gate` 走，包括只看一眼的命令。

```bash
SCOUT_GATE_TAG=<本任务名> scout-gate run --site <站名> -- <命令> [参数...]
```

- 站名用 `scout-gate status` 里 `sites` 列出的。没有就在配置里加一段，不要借用别的站名。
- 默认 `exclusive`，独占浏览器。命令只开自己的标签、用完就关时，可以加 `--mode shared`，和别的站并行。完全不碰浏览器的命令用 `--mode site`。
- 不愿久等就加 `--max-wait <秒>`。

## 失败了看什么

stderr 最后一行 JSON 写着 `code`、`retry`、`next`，照 `next` 做：

| retry | 怎么办 |
|---|---|
| `no` | 停下，把 `next` 原样告诉用户，不要重试 |
| `later` | 站点停着，先做别的事 |
| `yes` | 最多再试一次 |

退出码 75 表示这次命令没有执行，或者状态写不进去，都不能当成功。

## 不要做的事

- 站点停着的时候，不换命令、不换浏览器、不用用户日常的 Chrome 绕过去。
- 不自己运行 `scout-gate reset`。用户说已经登录或过了验证，才运行。
- 不替用户过验证码。请用户打开 http://127.0.0.1:16090/vnc.html?resize=scale 自己处理。画面密码由用户自己取：`docker exec scout-gate-browser cat /data/user-data/.vnc-password`，不要写进聊天或日志。
- 不关别人开的标签。
- 发布、评论、私信、下单这类对外动作，先得到用户当次同意。

## 写新脚本时

失败就打印一行 JSON，带 `error_code`，并以非零退出：

```json
{"ok": false, "error_code": "VERIFY_CHALLENGE"}
```

- 不再需要浏览器时，单独打印一行 `SCOUT_GATE_RELEASE`，后面的命令就能先用浏览器。
- 对这个站的请求全部发完、只剩本地处理或文件下载时，单独打印一行 `SCOUT_GATE_RELEASE_SITE`。
