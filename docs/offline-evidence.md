# 离线生成企业库原理图候选

此路径只处理已取得的本地资料。它不请求网络，不修改主清单、源稿或发布目录，不调用知识库。授权、产品在售状态、来源公开范围、内网分发限制和是否可入库均由后续企业流程复核。输出包含原始地址、文字层及争议内容，整个目录按来源中最严格的权限保存，不能整体发布或送外部模型。

## 1. 先列出图片与 PDF

在仓库根目录用已安装 requirements.txt 的 Python 运行。以下变量分别指产品资料快照、私有批次目录和源码修订。

```sh
umask 077
python -m scripts.build_product_manifest --source-root "$DOCS" \
  --source-rev "$REV" --inventory-only --inventory "$PRIVATE/inventory.json"
```

只读扫描产品页，另存候选清单。避免把仓库主清单或原文目录当作输出。原有 v1 清单继续采用图片优先、无图片时回退 PDF 的规则。两条路径都排除文件名为 `@handle.webp` 等格式的作者头像。候选清单附原始顺序、旧规则选中情况、链接标题、文件名版本提示和产品页头部的全部 SKU 候选。文件名和相似度只能辅助核对。尤其是主板和底座同页、旧图和新图同名时，分别检查图框、页次、装配条件和允许使用的产品。

已下载的图片和 PDF 可直接用下一步的 `--objects`。需要维护原有下载目录时，`scripts.fetch_schematics` 增加了三个独立选项。

- `--object-store DIR` 在替换相同序号的文件之前保存旧原件，并按完整 SHA-256 保存新原件。相同内容只存一次。损坏的同名对象不会被覆盖。
- `--offline` 仅在产品、输入指纹、URL、资源清单聚合摘要与本地文件哈希一致时复用旧文件。缺失或不匹配即报错。该命令会写入既有的下载与渲染目录，纯只读审计应直接用 `build_evidence`。
- `--reuse-verified` 允许缓存缺失时重新下载。仅在获准下载的独立任务中使用。缓存相符仅表示可以回放固定快照，同 URL 的远端内容仍可能变化。

## 2. 绑定产品和证据

使用旧版 v1 JSON，每个产品一稿。缺失 JSON 的旧 Markdown 单列维护，不从待核章节反推确认事实。生成前可对具有原始产品、资源清单的稿件执行 `scripts/validate_description.py`。该入口同时比对产品身份、输入指纹、资源 URL、顺序、种类、聚合哈希、页码和图片页哈希。直接导入历史 JSON 时，`build_evidence` 只校验其结构、内在引用、提供的绑定和本地字节，无法证明原始清单或产品修订的真实性。

可选的 `bindings.json` 使用 [schematic-bindings.schema.json](../schemas/schematic-bindings.schema.json)。键是原稿产品 ID。以下仅示意字段，运行时请换成真实的完整摘要、路径及已核对的事实 ID。

```json
{
  "demo-123456789abc": {
    "source_path": "unit/demo.md",
    "source_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "source_rev": "docs-revision",
    "skus": ["P001-V1B"],
    "hardware_version": "V1B",
    "protocols": {"i2c.md": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"},
    "assets": {
      "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {
        "source_url": "https://example.test/board.pdf",
        "role": "main",
        "version": "V1B",
        "skus": ["P001-V1B"],
        "pages": [1, 2]
      }
    },
    "regions": [
      {"id": "interface.j1", "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
       "page": 2, "region": [0.25, 0.5, 0.2, 0.12]}
    ],
    "approved": ["interface.j1"],
    "review_rev": "review-1"
  }
}
```

- `source_*` 记录当前产品页。原始 `product` 和来源 URL、摘要保留在原稿与证据层。换目录或升级产品资料后，不会自动移植原图结论。
- 提供 `assets` 时它构成明确的允许范围。遗失的 SHA 或超出绑定页次的事实暂停，新增图只提取独立证据。只取产品和涉及图纸的 SKU 交集。图纸另附 `role` 和 `version`，可保留来源给出的标题、配对候选及对比分数。附加图片不会自动成为某一 PDF 页的实证。
- `regions` 使用 fact ID 或 `component:U1`、完整 SHA、从 1 开始的资产内部页次和左上原点的相对坐标 `[x,y,w,h]`。图片按图像自身第 1 页定位，PDF 按阅读方向显示后的页面定位。未回图的记录不补造框。
- `approved` 表示提交者在本批次已核对原图。只有核验对象字节、所有涉及证据都有匹配局部框，且原稿已确认并无阻断项，才标记 `reviewed`。程序只核对绑定关系，不验证框中的电气语义和审核人身份。已有 `uncertain` 不会因此升格。
- 如果只有器件型号格读数不清，给产品绑定增加 `hold` 数组。每一项填写 `product`（原产品名）、`ref`（位号）、`old`（原稿料号）、`new`（待核候选）、`sha256`、`page`、`region`、`note`。位号、原值、SHA 和页必须唯一对应同一行。只清空候选稿这一格，保留器件作用与其他独立事实，原值和候选读数进入待确认事项。该器件行从普通结构化检索候选排除。复核时还需处理摘要、关键词、陈述及属性中重复的争议料号。工具不会在所有事实中全局替换同名字符串。

## 3. 生成与复跑

```sh
python -m scripts.build_evidence --facts "$PRIVATE/input/facts" \
  --bindings "$PRIVATE/input/bindings.json" --objects "$PRIVATE/objects" \
  --output "$PRIVATE/run-1"
python -m scripts.build_evidence --facts "$PRIVATE/input/facts" \
  --bindings "$PRIVATE/input/bindings.json" --objects "$PRIVATE/objects" \
  --previous "$PRIVATE/run-1" --output "$PRIVATE/run-2"
python -m unittest discover -s tests -v
```

输出使用独立空目录，完成后以最后生成的 `manifest.json` 为准。可重复传 `--objects`，按参数顺序查找完整摘要名文件或原始图片和 PDF。每次重新验哈希，按 SHA 去重。可选 `--copy-objects` 会额外保存原始字节到专属目录，需预留磁盘并沿用原图访问限制。缺件保留审查记录，不进入结构化检索候选。未提供任何本地对象时仍能整理旧稿，但 `search.jsonl` 为空。

| 产物 | 如何使用 |
| --- | --- |
| `original/<id>.json` | 原始输入字节，保留审批前字段、顺序和不确定性 |
| `drawings/<sha>.json` | 按原件去重。图片页摘要取原始字节。PDF 页摘要取 72 dpi 渲染 PNG，文字层每词保存 `[文字,x,y,w,h]`。扫描件无文字时不推断 |
| `artifacts/facts/<id>.json`、`generated_docs/*.md` | 成对的 v1 结构化候选和人读整表。企业导入前仍须严格核验原图和产品。源稿与成稿不要混配 |
| `evidence/<id>.json` | 当前产品、协议、硬件版本、图纸、页、局部框、来源置信度、审核状态及依赖摘要 |
| `relations.jsonl` | 审查用的器件、整条事实、逐脚、量值记录，包含争议项，不可直接作为确认索引 |
| `search.jsonl` | 经本地验哈希且状态为 `legacy` 或 `reviewed` 的私有候选。先限定产品、SKU、版本、角色、页和授权，再按位号、脚号查。仍须保留整表上下文和原图出处 |
| `review.json` | 待核、仅提示、缺件、附加图纸、同图型号差异和暂停项分列状态。问题数不等于错误数 |
| `manifest.json` | 所有文件摘要、规则和输入依赖、产品变更原因、移除清单与计数。移除只作提示，不自动删除历史资料 |

`--previous` 引用可信的上一份完整快照。输入未变时 `actions.unchanged` 为全部产品，业务文件摘要相同，清单的动作和差异字段会改变。原图和文字层都校验通过才复用 PDF 解析结果。产品层每次重算，分别比较原稿、产品页与版本、协议、图纸和页、审核、共享图纸差异、文件名、生成与校验规则摘要。新增或删除关联稿时可能影响同图复核队列。保留的旧审核在对应关系、图纸、产品上下文、协议、局部框或校验规则变化时暂停。重新核实后给出新的 `review_rev`。不要用新的批次号自动续审。首次独立构建以提供的审核说明为起点，无法追溯未提供的历史审核。

## 4. 审核和字段边界

- `reference=J1`、`assembly=NC`、`pin5=U2.VOUT`、`pin6=GND` 表示图中 J1 标注 /NC，第 5、6 脚仍有图示连接。DNP、DNI、NC、未注明分开保留，均不能据此断定实际装配。原图明确断开的脚才写 `pin7=NC`。只有脚名写 `pin7_name=ANT`，不补成网络。脚名和网络都清楚时写 `pin4_name=IN` 和 `pin4=SYS_P050`。
- 单一位号下的 `pin_1` 可规范为 `pin1`。`pins1_2=1:GND,2:SCL` 保留原字段并增加逐脚记录。未编号的压缩列表、差分对简写、成组位号、未明确左右顺序的描述不自动扩展。对端、网络、未连接、仅有原文和未知连接分别标记。原稿把脚名误写成网络时仍需回图。
- 原值和标准单位并存。十进制字符串避免浮点误差。紧凑电路中的亨级电感列入暂停，射频匹配位的 R 标号配 nH、L 标号配 0Ω、部分引脚列表等列入提示。电压标签不证明工作范围、方向或实测值。
- 复合标注只在证据侧文件拆解。`22 µF / 16 V` 的主值保存为 `0.000022 F`，副标注 `16 V` 单列到 `ratings`。`6.8uH/3012` 保留 `0.0000068 H` 和 `package` 后缀字面值 `3012`，不推出封装尺寸。多值清单、无单位的编码和不确定的斜杠组合不拆解。
- 同一原图、同一页、同一位号范围内核对引脚重复、冲突、脚数越界、明确料号矛盾、页次和装配标记。单条旧稿存在冲突时只暂停受影响的记录。相同 SHA 的多产品料号写法差异仅进入回图队列，不按多数票裁决。不跨主板和底座、不同修订或产品继承装配结论。
- `legacy` 表示保留旧稿确认标签。它未经过本轮逐项回图。文字层、格式校验、规则命中和哈希核验都不能代替原图连线核对、BOM 或硬件验证。
