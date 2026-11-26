# 无障碍教材的成组制作与领取

本项目资料用于跨单位交接演练。记录和名称均为合成，时间、角色与对象编号在同一份资料内保持原始对应。

## 资料格式

`data/` 按来源分存 UTF-8 JSON 对象数组，`data/format.json` 描述各来源字段、引用和单号作用域。对象中的空值表示材料未提供相应事实，具体含义见后文。

chapters 以材料对象号表达具体版本的章节，材料 digest 代表制作所用内容。modes 的 mix_cover 相同、学校已允许组合、且各临时读法对该申请目标均明确许可时，才可以组合进临时交付。学校允许替代不代表已同意领取，需要一次实际确认。max_active 是同一制作方同时可接的未完成委托上限。deliverables 是制作方到达回执的样式，演练系统可把它连到实际接单号，验收员另行核验内容及读法。locator 是合成归档定位符，服务无需下载书稿。

## 本地使用

使用 Python 3.11.2 标准库。检查样例数据及随附的本地接口契约时，在本项目根目录运行：

```bash
python3 -m unittest discover -s tests -v
```

启动交接后端：

```bash
python3 -m handoff.server --db handoff.sqlite3 --seed-data data --port 8000
```

服务提供学校看板、制作方看板、核验队列，以及申请、临时读法确认、委托领取/到期/取消/换派、
外部回执、独立核验、成组领取、正式版补齐和实际交付范围纠正等 JSON 接口。完整路径与示例见
[`docs/api.md`](docs/api.md)。

也可以不启动 HTTP 服务，直接调用领域服务：

```python
from handoff import HandoffService

svc = HandoffService(":memory:", data_dir="data")
print(svc.school_board("s01"))
print(svc.vendor_board("vendor-a"))
print(svc.verifier_queue())
```

核心不变量包括：

- 成组领取要求同一读法下全部章节齐备，且组合读法的 `mix_cover` 相同并满足学校许可/单次确认；
- 新组按编辑确认的当期书版摘要选材；共用素材变更后，旧成果即使曾通过格式核验也不能补入新组；
- 晚到或被换派委托的真实回执会保留，但不能自动交付；接管后采用原产出需要核验员载明理由；
- 同一学校申请的同一章和实际读法最多有一个占用中的验收位，同一合格成果可被多校引用；
- 纠正只指向某次实际交付并只替换该校验收位，原交付套仍可追溯，其他学校的确认范围不受影响。
