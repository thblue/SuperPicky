---
name: batch-identify
description: 对用户指定的照片目录用 SuperPicky 批量检测、识鸟、评分、视频封面入库和多鸟逐框复核。适用于跑批、增量处理、生活照快速处理、DPP 伽马重跑及处理后的对账。只审查代码或解释流程时不执行跑批。
---

# SuperPicky 批量识别与多鸟复核

默认以「库目录、文件名前缀、bird_index」定位每只鸟。一个文件可以有多只主鸟、次鸟和未定种框。照片表只有一个代表种名，不能代替多鸟记录。按用户指定范围处理，逐目录记录结果。排查程序只用临时库或 `scripts_dev/_backfill_sandbox/`。

## 1. 运行前

- 确认目标路径、拍摄国家、常规或生活照模式、首次或增量处理。路径有歧义先核实，不猜测私人目录。只做复核时跳过批处理，直接走第 3 节。
- 在项目根目录运行。下文 `python` 指项目虚拟环境解释器，Windows 用 `.venv/Scripts/python.exe`，macOS 用 `.venv/bin/python`。路径按一个参数传递，文本与 JSON 用 UTF-8。
- 检查布局、是否归类移动、元数据写入、自动清理和识鸟开关。预先保存 `core.recursive_scanner.media_keys` 返回的两个键集合。RAW、同名 JPEG 和 HEIF 只算一个照片键，排除隐藏项、临时文件、过滤前缀和封面 JPEG。若不同视频产生相同封面键，单列冲突。
- 同一库只允许一个写者。重跑或批量修正前关闭编辑该库的程序，使用 `tools.sqlite_utils.backup_database` 创建并校验唯一命名的数据库快照，在无并发编辑时另存 `.superpicky/meta/`，保留人工编辑记录。若涉及照片移动或元数据修改，另核实回退方法。备份失败即停止写入。
- 不直接复制活动中的 report.db，不强制 checkpoint，不把多机共享 WAL 当作安全并发。遇网络盘锁或一致性异常，停写并检查部署。不要直接写 SQL、手改 sidecar，或在 BirdIndex 引入写者。

## 2. 运行

常规鸟片用以下参数。国外目录替换国家码，其他配置遵循用户当前设置。

```bash
python -X utf8 superpicky_cli.py process -i "<目录>" --birdid-country CN -c 40 --birdid-threshold 40
```

- `-i` 显式开启识鸟。`-c 40` 控制检测及评分入口，`--birdid-threshold 40` 控制鸟种采纳。V2 名额由配额配置决定。
- 生活照加 `--lite`，本次关闭瓦片和无鸟补救重扫，视频抽帧上限 8。说明低置信小鸟可能漏检。正常鸟片不用此选项。
- 只处理增量时加 `--only-new`。新视频与新照片独立检查。只在用户排除视频时用 `--no-videos`。已有封面记录不会自动重建。
- 观察处理进度、错误和最终退出状态。DPP 预读可能暂时无输出。一个目录失败时保留日志，核对部分成功的记录再决定重试，避免盲目重跑。

## 3. 对账与多鸟复核

按目录运行下列只读工具。输出默认保存在项目沙箱，日志也留在本地。国外目录同步替换 `--no-gps-country`，无法确定国家可传 `none`。

```bash
python -X utf8 scripts_dev/spb_check_suspects.py "<目录>" --rules geo,rare,low,unknown --no-gps-country CN
python -X utf8 scripts_dev/spb_audit_video_species.py "<目录>" --check-files --details
python -X utf8 scripts_dev/spb_audit_video_species.py "<目录>" --birds
python -X utf8 scripts_dev/spb_scan_key_splits.py "<目录>"
```

1. 对比运行前输入键、已知库键、处理后 photos 键及有鸟 sidecar 键。区分新增、跳过、失败、历史残留和缺失，不能仅凭总数相等报告无丢失。视频有鸟通常 2 星，低置信可为 0 星，无鸟 -1 星。已归类的视频按运行前清单核对。无视频或明确排除时无需巡检视频。
2. `--check-files` 检查顶层视频是否缺封面记录以及高星有鸟封面是否缺检测记录。缺框需人工核对，不能据此抹标或覆盖人工修改。`--birds` 按实际框列主鸟、次鸟。照片数、封面数、框数分别统计。
3. 命名巡检逐框比对中文名、英文名和学名，照片种名可匹配多个主鸟之一。退出码 0 表示通过，1 表示有冲突，2 表示读取或参数错误，3 表示无已知冲突但仍有无法核验项。缺字段、参考库名称歧义均需保留待核验。
4. 逐框核对分布存疑、每种不超过两张且有星、低于 60% 和未定种的记录。分布和出现频次只用于筛查。检查每张命中图，必要时对照全帧、前后各两帧和同一位置的鸟。不同鸟不能共享判定。生活照同样检查，馆养活鸟保留。
5. 看不清时对指定框执行增强，序号使用报告的实际值，不能自行加一。普通 RAW 复核在内存提取预览，增强模式直接解码原片。出现两种坐标候选时对照定位图确认目标。无法定位、解码失败或证据不足一律列为待核对，不能当成无鸟。直接查看本地图片，无需 HTTP 服务。

```bash
python -X utf8 scripts_dev/spb_check_suspects.py "<单库>" --file IMG_001 --bird-index 1 --enhance
```

## 4. 修正与写入边界

- 默认入口是 `spb_browse.py "<目录>"` 中的多鸟编辑器。向用户提供入口，按需要打开。按框改种、软删明确误检的框、选择最多三个主鸟种。保存后回读照片、有效框、主鸟选择、sidecar 和人工 edits，核对未涉及的鸟与星级。
- 活鸟种名不明时保留有鸟状态和有效框，原标签有疑问时列入报告。不得凭群体基准率、地区分布、低置信、增强伪影或识别困难自动统一种名、删除或降星。
- 旧 `spb_rename_species.py photo` 仅保留对外兼容。它可能同时改变多个同名框。`photo --wipe` 清除整张照片的所有识别并转为无鸟，会移除 sidecar 和缓存预览。它不能用于单框操作或退回未定种。常规复核不执行。
- 仅在用户要求整库同种操作、且已逐张确认受影响的所有主鸟和次鸟时才考虑 `species`。先运行不带 `--apply` 的预演，核对 photos、detections、to_no_bird 和仅主鸟列表命中范围。输入有变化必须重新预演。数量不符、范围无法确定或写入异常均停止。保留完整日志，解析 stdout 末行完整 JSON 并核对退出码、status、soft_deleted、changed_detections、sidecars_written 等。不要在解析失败后直接重试。

## 5. 可选维护

- V2 重定星使用 `superpicky_cli.py rerate-v2 "<目录>" --min-conf 0.4` 先预演，核对自检、人工星级和配额后才执行。V2 不用 restar。封面不参加配额重排。
- 未定种回捞使用 `scripts_dev/backfill_species.py "<目录>" --threshold 40 --country CN` 先预演。只有需要且确认不会覆盖人工编辑才加 `--execute`。回捞后按框复核。生活照默认不做额外回捞。
- 有鸟但日期缺失时用 `scripts_dev/backfill_rescued_exif.py "<目录>"` 预演，确需回填时加 `--execute`，再用 `scripts_dev/reexport_sidecars.py "<目录>"` 同步。此步骤与是否向原片写 XMP 分开判断。
- DPP 伽马只处理跑批后发生的变化或未消化旧批次。先 `scripts_dev/refresh_gamma_previews.py "<目录>" --dry`，确认变更再去掉 `--dry`。依次预演并按需执行 `recalc_gamma_scores.py`、`backfill_species.py`、`rerate-v2 --min-conf 0.4 --metrics-rebuilt`。每步成功再继续。`--metrics-rebuilt` 会重新计算人工星级，先保存并核对人工改星清单，未经确认不覆盖。无指标变化时跳过。
- 工具参数参见 `scripts_dev/README.md` 和 `dev-docs/howto/PROCESS_QUICKSTART.md`。所有预演只按实际输出判断，不把预演成功等同于执行成功。

## 6. 汇报

逐目录报告星级、视频、主鸟和次鸟、已定种与未定种、失败或跳过、对账差异和耗时。生活照简报以有鸟清单为主。对变更给出文件、鸟序号、原状态、新状态和依据，另列待核对项。区分已查看图像与仅生成清单。若做维护，再报告备份路径、人工编辑保护及前后差异。
