"""Publication-stage judgments: edit the copy, inherit adopted production work."""
import json

from .stages import WRITABLE

PROTOCOL = 1
INSTRUCTION = (
    '【发布文案审核范围】你只审当前 content 的发布标题、正文、标签、扩展发布字段、配乐说明和音乐对位。'
    'adoptedContext 是已经采用的故事摘要与分段时窗，只用于核对文案是否准确、配乐是否对应；不是待审核稿。'
    '继承已采用的故事、剧本、素材、分镜及提示词结论，不重新评价镜头动作、猫的姿态、道具、机位或素材质量，'
    '不得要求修改 publishBasis、adoptedContext、上游正文或重跑已完成部分。'
    '核对标签能否从本集梗概找到依据，后台搜索词能否继续补足本集真实的搜索角度，公开话题是否适合对应平台；去掉无关热点、误导词、虚构活动及同义堆叠。仅有字数余量不能要求凑满；固定品牌标签由系统添加。'
    '本阶段内容没有实际问题即 adopt；需要修改时，仅退回本阶段有问题的字段。'
    'revise 必须另附 fixes 数组，每项为 {"field":"本阶段可写字段",'
    '"quote":"当前该字段中的准确原文","instruction":"只修改该字段的具体改法"}。'
    '缺失或空字段可用空 quote 说明补什么；不能把参考资料中的句子当成当前发布稿引文。'
    'reason 说明本阶段采用或退回理由，不加入上游重审要求。'
)


def material(wb, db, cid, eid, version, settings):
    basis = wb._publish_basis(db, eid)
    project = db.execute('SELECT project_id FROM episode WHERE id=?', (eid,)).fetchone()[0]
    # Do not send script prose or shot actions as review targets. Timing and
    # native audio flags are enough to check the copy's music cues against it.
    context = dict(synopsis=basis.get('synopsis', ''), versions=basis.get('versions', {}),
                   segments=[{k: row[k] for k in ('segment', 'at', 'nativeBgm', 'silent') if k in row}
                             for row in basis.get('segments', [])])
    history = []
    for row in db.execute("SELECT reason,detail FROM ai_decision WHERE continuous_id=? AND stage='publish' "
                          "AND kind='expert_judgment' ORDER BY rowid", (cid,)):
        detail = json.loads(row['detail'])
        if detail.get('publishReviewProtocol') == PROTOCOL and detail.get('decision') == 'revise':
            history.append(row['reason'])
    return dict(version=version['id'], stage='publish', publishReviewProtocol=PROTOCOL,
                content={k: v for k, v in version['content'].items() if k in WRITABLE['publish']},
                adoptedContext=context, settings=settings, publishSettings=wb.publish_settings(project),
                writableFields=list(WRITABLE['publish']),
                revisionHistory=dict(completedRounds=len(history), recentReasons=history[-3:]))


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def validate_fixes(answer, content):
    if answer.get('action') != 'revise':
        return []
    fixes = answer.get('fixes')
    if not isinstance(fixes, list) or not fixes:
        return ['发布返修须在 fixes 中指出当前发布稿的具体字段与原文；不得重审已采用的分镜']
    for fix in fixes:
        if not isinstance(fix, dict) or fix.get('field') not in WRITABLE['publish']:
            return ['fixes.field 只能是发布文案本阶段可写字段，不能修改上游或参考资料']
        if not isinstance(fix.get('instruction'), str) or not fix['instruction'].strip():
            return ['发布字段返修须写明具体改法']
        quote = fix.get('quote')
        texts = list(_strings(content.get(fix['field'])))
        if not isinstance(quote, str) or (quote.strip() and not any(quote in text for text in texts)):
            return ['返修引文须来自当前发布稿对应字段，不能引用已采用分镜的动作']
        if not quote.strip() and any(text.strip() for text in texts):
            return ['非空发布字段须指出当前稿中的准确原文']
    return []


def repair_reason(answer):
    # Only the validated, field-bound requests become writer instructions.
    return '\n'.join(f"{fix['field']}：原文 {fix['quote']!r}；{fix['instruction']}" for fix in answer['fixes'])
