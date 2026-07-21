# drama-soft-site

短剧 Soft 播放站 + 鉴权网关（OpsHub drama 交付前端）。

**Snapshot:** 2026-07-21  
**Live (may change):** Cloudflare Quick Tunnel → auth gateway `:8076` → static site.

## 组件

| 路径 | 说明 |
|------|------|
| `auth/app.py` | 鉴权网关（guest 看榜 / 共享密码进 play+library） |
| `site/play/` | Soft 播放器（`?id=slug&mode=soft&batch=EP01-EP10`） |
| `site/library/` | 剧库 A–Z（默认「有集优先」） |
| `site/board/` | 榜单状态机 |
| `site/title/` | 剧详情 |
| `tools/` | soft 打包、榜单构建、从 Drive 扩合集、localize worker |
| `tools/range_static_server.py` | 支持 Range 的静态文件服务（`:8074`） |

## 本地运行（开发）

```bash
# 1) 静态站（无鉴权）
python3 tools/range_static_server.py \
  --directory ./site --bind 127.0.0.1 --port 8074

# 2) 鉴权网关（代理 site）
export DRAMA_SOFT_SITE=/absolute/path/to/drama-soft-site/site
export DRAMA_SOFT_MEDIA_ROOT=/path/to/subtitles   # soft-batches 真实目录
export DRAMA_INVITE_PASSWORD='your-shared-password'
python3 auth/app.py   # :8076
```

必须设置环境变量：`DRAMA_INVITE_PASSWORD`（及可选 `DRAMA_ADMIN_PASSWORD`）。**仓库内不存放明文密码。**

## 数据布局（运行时）

生产 VM 上 soft 媒体不在本仓库内，而在：

```
/opt/opshub/state/drama/subtitles/<slug>/soft-batches/EP01-EP10/*.mp4
site/titles/<slug>/EP01-EP10 -> symlink to soft-batches
site/titles/<slug>/catalog.json
```

鉴权网关需允许 `titles/` 软链 resolve 到 `DRAMA_SOFT_MEDIA_ROOT`（已实现）。

## 近期改动（本提交）

- 修复 soft 视频经鉴权网关 403（SITE 外软链）
- 支持 HEAD / Range / 大文件流式
- 剧库默认「有集优先」；soft-ready 用 catalog 集数（避免显示 0 集）
- `tools/extend_soft_from_drive.py`：从 Drive 拉后续集扩 soft 合集
- 播放流量说明：soft 走 VM 本地文件，非 Drive 直出

## 不包含

- 视频 / 字幕成品 / Drive 凭据 / `auth.db` / 真实 library·board 全量 JSON

## 相关

- OpsHub: https://github.com/gog5-ops/opshub  
- Narto no-video: opshub#302 / PR#303  
