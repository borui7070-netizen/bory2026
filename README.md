# GitHub 高星项目 Top 100 追踪

每月在 GitHub 官方仓库搜索 API 读取全球公开非 Fork 仓库的累计 Stars，保存前 300 名。月报和季报列出前 100 名，提供中文 Markdown 及 Excel 可读的 UTF-8 BOM CSV。

- [月报与 CSV](reports/monthly/)
- [月初快照](data/snapshots/)
- [GitHub Actions 工作流](.github/workflows/github-top100.yml)

默认按洛杉矶当地时间每月 1 日 00:15 采集。每年 1、4、7、10 月另生成上一季度的报告，保存于 `reports/quarterly/`。GitHub 可能延迟启动，报告使用实际观测时间。首次于 2026-12-01 晚间建档，首期只有规模档，增长等级待评。

在项目根目录运行以下命令。推荐 Python 3.11 或更新版本。

```sh
python3 track.py run
python3 track.py run --period 2026-12
```

第一条为当前月份运行，第二条复用指定月已确认快照。缺少历史快照时，采集器会报告缺口。GitHub Actions 的手动入口为 Actions → GitHub 高星项目 Top 100 追踪 → Run workflow；也可在已登录的 GitHub CLI 运行：

```sh
gh workflow run github-top100.yml --repo borui7070-netizen/bory2026 --ref main -f period=2026-12
```

`tracker_config.json` 的 `mode` 可选 `both`、`monthly` 或 `quarterly`。运行参数 `--mode` 只改变本次输出；三种模式都保存月度快照。如改用北京时间，将配置的 `timezone` 和工作流的调度时区一并改为 `Asia/Shanghai`。

仓库 ID 用于衔接改名和进出榜记录。快照保存查询门槛、返回数量、请求页、各页观测时间和 GitHub 请求 ID。失败诊断写入 `data/diagnostics/`。首期之后的增长计算及评级口径见每期报告。

中文用途按仓库 ID 维护在 `data/descriptions_zh.tsv`。首期覆盖全部 300 个仓库。新入榜且尚无人工说明的项目优先取仓库中文自述。对可识别的英文简介，Actions 可以在运行器内翻译并保存来源指纹；机译会标注，缺乏可靠简介时会提示人工核实。
