# netease2spotify

[![ci](https://github.com/qiushanlin4/netease2spotify/actions/workflows/ci.yml/badge.svg)](https://github.com/qiushanlin4/netease2spotify/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.9%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![deps](https://img.shields.io/badge/runtime%20deps-requests%20only-brightgreen)](requirements.txt)

把**网易云音乐**的歌单和「我喜欢的音乐」搬到 **Spotify**，可断点续跑、可重跑、可复现。

在 8053 首歌 / 36 个歌单 / 1154 首红心的真实账号上跑通过：歌单命中 87%、红心命中 90%。

```bash
python -m n2s all --from-client      # 导出 → 匹配 → 导入 → 出报告
```

---

## 特点

- **不碰 Spotify 的 OAuth**（可选）。默认直接驱动 Spotify 桌面客户端自带的 `spotify_cli`，你已经登录的账号直接干活，零配置。
- **不碰网易云的网页登录**。默认从本机已登录的网易云客户端里读出 cookie（Windows DPAPI + CEF AES-GCM 解密），扫码只是兜底。
- **断点续跑**。导出 / 匹配 / 导入各有独立状态文件，跑到一半断了，重跑从断点继续，不重复建歌单。
- **匹配可解释**。不是黑盒 embedding，而是一个能读懂、能调参的评分函数，误判可以单独捞出来看。
- **会把「错配」和「没找到」分开报**。同名不同歌手（翻唱、搬运、remix）默认**不收**，单独列进 `covers.txt`，要不要收你说。

## 快速开始

```bash
git clone https://github.com/qiushanlin4/netease2spotify.git
cd netease2spotify
pip install -r requirements.txt

python -m n2s whoami --from-client     # 确认能读到网易云账号
python -m n2s all                      # 导出 → 匹配 → 导入 → 出报告
```

`all` 是四步的串联，等价于：

```bash
python -m n2s export --csv --txt   # 抓歌单，顺手导出 CSV/TXT 备用
python -m n2s match                # 逐首在 Spotify 上找
python -m n2s import               # 建歌单、塞曲目、红心入库
python -m n2s report               # 生成 report.md / unmatched.txt / covers.txt
```

中途断了就再跑一遍，已完成的会跳过。

## 装什么

- Python 3.9+
- `requests`
- Spotify 桌面客户端（桌面后端）**或** 一个免费的 Spotify Developer App（Web 后端）
- 网易云音乐桌面客户端（`--from-client` 用），或手边的 cookie / 手机扫码

`requirements.txt` 只有 `requests`。`cryptography` 和 `qrcode` 都是可选：前者缺失时 `--from-client` 会提示改用手动 cookie，后者缺失时二维码会打印成链接。

## 两种 Spotify 后端

| | 桌面后端（默认） | Web 后端 |
|---|---|---|
| 需要什么 | 装好并已登录的 Spotify 客户端 | Spotify Developer App 的 client id |
| 授权 | 无 | 浏览器 OAuth PKCE |
| 平台 | Windows / macOS / Linux | 任意 |
| 适合 | 个人本机迁移 | 服务器、CI、无人值守 |

Web 后端用法：

```bash
python -m n2s spotify-login --client-id <your-client-id>
python -m n2s --backend web all --cookie "<网易云 cookie>"
```

在 [developer.spotify.com](https://developer.spotify.com/dashboard) 建 app 时，Redirect URI 填 `http://127.0.0.1:8888/callback`。

## 三种网易云登录方式

按优先级从高到低：

```bash
# 1. 直接给 cookie（任何平台，最快）
python -m n2s --cookie "MUSIC_U=...; __csrf=..." whoami

# 2. 从已登录的桌面客户端读（Windows，零操作）
python -m n2s --from-client whoami

# 3. 扫码
python -m n2s --qr whoami
```

`--from-client` 做的事：在 `%LOCALAPPDATA%\Netease\CloudMusic\webapp*\` 里找到 CEF 的 cookie 库，把 `LocalPrefs.json` 里的 master key 用 DPAPI 解开，再用 AES-256-GCM 解出 `MUSIC_U`。读之前会先 `sqlite3` 在线备份一份副本，不锁原库、不改原文件。

> 从客户端读出来的 cookie 会存进 `<state>/credentials.json`，之后不带参数也能用。这个文件等同于你的登录凭证，别提交到 git。

## 匹配是怎么做的

`n2s/match.py` 的打分：

```
分数 = 标题相似度(difflib)
     + 0.35   标题完全相同
     + 0.15   标题互相包含
     + 0.65 × min(歌手相似度, 0.85)
     − 0.05   时长差 > 25 秒
```

- **歌手权重高于标题**：标题对的另一首歌通常不是你要的，歌手对的另一版（remaster / live / feat.）通常就是。
- **歌手相似度封顶 0.85**：避免「歌手完全匹配 + 标题完全匹配」把翻唱硬推过线。
- **拉丁文歌手否决**：两边都是拉丁字母且歌手相似度 < 0.30 时，分数乘 0.40。中日韩歌手不适用这条 —— `周杰伦` 和 `周杰倫`、`陈奕迅` 和 `Eason Chan` 的字符相似度会归零，一刀切会把正确结果也砍掉。
- 默认阈值 0.62，在 8k 首真实曲库上调出来的；短标题再低就会大量误判。

被否决的同名结果不丢，写进 `covers.txt`，长这样：

```
Creep - Radiohead  [best guess: Creep / Postmodern Jukebox]
```

想连翻唱一起收：`python -m n2s --allow-covers match`。

调参：`--threshold 0.7` 更严，`--workers 16` 更快（会被 Spotify 限流打回来，见下）。

## 性能与限流

- **Spotify 搜索**是唯一真正慢的一步：一首一次 `spotify_cli search`，8 线程并发，8k 首约 12 分钟。结果全量缓存进 `match_cache.json`，重跑不再搜。
- **写入**走 `spotify_cli library batch`：一次进程、一个 JSON manifest、跑完一整批操作。这条路径把导入从「每 100 首一次进程」压到「一次进程跑完」，实测两个操作 1.06 秒。歌单内每 100 首一批，红心每 50 首一批。
- **网易云限流**很凶，会返回 `code 405 / 406`（"操作频繁"）。客户端对这两个码单独走长退避，导出阶段失败的歌单会在后面几轮补抓；仍然失败就保留上一次的导出，绝不静默删库。

## 状态目录

默认 `<state>`：

- Windows `%APPDATA%\netease2spotify`
- macOS `~/Library/Application Support/netease2spotify`
- Linux `$XDG_DATA_HOME/netease2spotify`

用 `--home DIR` 或环境变量 `N2S_HOME` 改。

```
credentials.json     网易云 cookie（敏感）
playlists.json       账号下的歌单原始列表
export/<id>_<名字>.json   每个歌单的曲目（source of truth）
export_index.json    导出的索引
match_cache.json     曲目 key -> Spotify URI
transfer_state.json  每个歌单的导入进度
report.md            迁移报告（含每歌单 Spotify URI）
unmatched.txt        没匹配上的曲目
covers.txt           同名不同歌手，被刻意跳过的曲目
```

整个目录可以随时删，重跑会重新生成；删了等于从零开始。

## 命令参考

全局开关：`--home` `--cookie` `--from-client` `--client-root` `--qr` `--backend {desktop,web}` `--cli` `--client-id` `--threshold` `--workers` `--allow-covers` `--verbose` `--dry-run`

| 命令 | 作用 |
|---|---|
| `whoami` | 打印账号、歌单数、曲目总数；`--no-save-cookies` 不落盘凭证 |
| `export` | 抓歌单到 JSON；`--csv` / `--txt` 额外导出 TuneMyMusic 能吃的格式 |
| `match` | 逐首在 Spotify 搜索并缓存；`--limit N` 只跑前 N 首（冒烟用） |
| `import` | 建歌单 / 塞曲目 / 红心入库；`--only ID...` 只处理指定歌单，`--force` 重导，`--no-liked` 跳过红心，`--description` / `--public` 控制新歌单属性 |
| `all` | export + match + import + report |
| `report` | 只重写报告 |
| `verify` | 抽 `--sample N` 首核对是否真的在库里 |
| `spotify-login` | Web 后端的 OAuth 授权 |

`--dry-run` 只解析不写入，用来先看匹配率再决定要不要真导。

## 常见问题

**`spotify_cli` 找不到？** 传 `--cli` 指向它，或设 `N2S_SPOTIFY_CLI`。Windows 上它在 `%APPDATA%\Spotify\spotify_cli.exe`；Microsoft Store 版本要多扫一层 `WindowsApps`。

**报 `client connection failed`？** 桌面客户端没在跑。本仓库会自动尝试拉起 `Spotify.exe` 并等它；仍失败就手动开一次。

**某个歌单是空的 / 少了几首？** 看日志里的 `!!` 行。网易云下面有大量灰色版权曲目，接口直接不返回，属于源头缺失，不是程序跳过。

**能只迁一个歌单吗？** `python -m n2s export` 之后 `python -m n2s import --only 1234567890`。

## 许可

MIT，见 [LICENSE](LICENSE)。

这个工具只读写**你自己账号**的数据，用的是你本机已登录的会话。请勿用于批量抓取他人歌单。
