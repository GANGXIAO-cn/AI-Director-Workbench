# 本地系统规范（Workspace Rules）

## 沟通与表达规范：说话要能够让人容易理解（说人话）

1. **用大白话沟通**：
   - 跟用户汇报进展、分析作品、说明问题或总结结果时，必须使用自然、直白、通俗易懂的日常语言（站在导演、制片和创作者的视角说话）。
2. **禁止堆砌技术黑话与底层符号**：
   - 除非用户主动要求查看代码或底层实现，否则在日常回复中**严禁堆砌**代码函数名、数据库表名、内部字段名、冗长的乱码 ID（UUID）或版本哈希号。
3. **结论先行、具体直观**：
   - 先直接给结论（比如：成了没、画面好不好、卡在哪了、怎么解决）。
   - 描述问题时，直接说具体的剧集、镜头编号（如第 3 镜）、角色动作、道具和画面表现，不要用抽象的程序术语绕弯子。

## 所有改动前必须检查系统基本规则

本要求适用于整个项目。任何改动前，先阅读根目录的[系统基本规则](系统基本规则.md)，逐条核对本次改动涉及的阶段、审核对象、返修范围、决定人和专家模式是否需要用户操作。代码、提示词、技能、界面、测试、方案和恢复流程的改动均适用。

如拟议改动与导演已确认的规则冲突，调整改法。**未经导演本人对具体变更明确同意和认可，不得新增、修改、取消、绕过规则或设置例外。任何不符合规则的改动一律判为违规，不得实施。** 导演明确下达的新规则直接生效，同时更新基本规则文档。维护人员只改系统，在制项目由工作台按既有流程执行。验证时要覆盖受改动影响的规则。

## 项目验证要求

1. **验证环境**　制作流程测试使用隔离目录、模拟模型和模拟出图服务。正式剧集只读，复现时只取所需记录。禁止向在制剧集派单、出图、改采用版或为测试重启正式工作台。
2. **回归命令**　核心制作流程改动前后，从仓库根目录运行下列 8 项核心回归，并加跑本次故障用例。后端全量核验用 `python3 validation/workflows/regression.py`。前端改动按范围在 `web/` 运行 `npm run typecheck` 和 `npm run build`，交互变更再运行对应的隔离页面检查。交付时注明实际运行的检查。
3. **行为验收**　涉及阶段推进、局部返修、暂停恢复或选图复用时，核对实际派单阶段、次数、修改的镜头和采用的素材版本。目标动作须完成，越级派单、重复派单和无关镜头改动均须为零。错误任务即使随后被拦截，也算验收失败。

```bash
PYTHONPATH=server python3 -m pytest -q \
  server/tests/test_batch2_local_revision.py::test_note_only_and_06_correction_leave_worksheet_and_pending_work \
  server/tests/test_note_protocol.py::test_board_grid_repair_reviews_only_its_named_shot_and_resumes \
  server/tests/test_note_protocol.py::test_legacy_board_scene_repair_preserves_the_07_source_and_director_choice \
  server/tests/test_bounded_judgments.py::test_worksheet_selection_survives_rule_edit_but_checks_actual_candidate \
  server/tests/test_plan_scene_review.py::test_case4_5_revision_handoff_no_cross_scene_and_untouched_scene_inherited \
  server/tests/test_continuous_wake.py::test_restart_resumes_running_but_not_director_pause \
  server/tests/test_bounded_judgments.py::test_manual_resume_retries_failed_business_reply_but_not_success \
  server/tests/test_remake_workflow.py::test_compare_versions_and_adopt_only_once
```
