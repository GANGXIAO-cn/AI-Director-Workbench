"""Isolated fixtures for the fixed-role boundary. No real media or model calls."""
import json

import pytest

from workbench import fixedvideo, officialh3, videoformats
from workbench.promptassembly import assemble
from workbench.remake import RemakeStore
from workbench.h3rework import apply_shot_edits

STANDARD = {
    "roles": {
        "milo": {"name": "MILO", "video_zh": "胖橘猫，外观和服装以参考图为准。", "sha256": "orange"},
        "leo": {"name": "LEO", "video_zh": "精瘦棕灰色虎斑猫。", "sha256": "tabby"},
        "woman": {"name": "女主人", "video_zh": "女主人，服装按本段场景指定。"},
    },
    "pair_rules": {"milo+leo": {"video_zh": "两猫身高相近，MILO的躯干宽度约为LEO的两倍。"}},
}
H3 = """subject_definitions:
<Subject 4> is MILO, a pink cat from <Picture 2>.
<Subject 3> is LEO, a red cat from <Picture 1>.
<Subject 1> is a cart from <Picture 3>.
summary:
The cats run.
retention_analysis:
<Subject 4> (appears in [Shot 1]): partially_preserved - change the face.
<Subject 1>: fully_preserved - Keep the cart.
detailed_description:
[Shot 1] The muddy cats run.
overall_soundscape:
Footsteps.
non_diegetic_music: N/A"""
HAPPY = """Reference media:
Image 1 defines LEO across Shots 1–3: a red cat.
Image 2 defines MILO, a pink cat.
Image 3 shows the cart.
Story and camera:
The cats run.
Shots:
[Shot 1] 0–2 s | The muddy cats run.
Sound:
Footsteps.
Music: None"""


def build(fmt, text, labels, *, grid=False):
    refs = [dict(label=f"图片{n+1}", kind="image", assetVersionId=str(n+1), grid=grid)
            for n in range(1 if grid else 3)]
    scaffold = dict(prompt_format=fmt, refs=refs, fixedRoles=fixedvideo.rules(STANDARD, labels, grid=grid))
    result = assemble(dict(txt=text), scaffold)
    assert result["refs"] == refs
    assert assemble(result, scaffold) == result
    return result


@pytest.mark.parametrize("fmt,text", [("happywan", HAPPY), ("h3_official", H3)])
def test_two_cats_follow_reference_order_and_retain_shots(fmt, text):
    result = build(fmt, text, {"milo":"图片2", "leo":"图片1"})
    actual = result["txt"]
    assert actual.count(fixedvideo.PAIR) == 1 and actual.count(fixedvideo.MATCH) == 2
    assert "pink cat" not in actual and "red cat" not in actual
    assert "furry front paws" in actual and "hind legs" in actual
    heading = "detailed_description:" if fmt == "h3_official" else "Shots:"
    assert actual.partition(heading)[2] == text.partition(heading)[2]
    changed = apply_shot_edits(actual, [dict(shot=1,before="The muddy cats run.",after="The muddy cats pause.")])
    assert changed == actual.replace("The muddy cats run.", "The muddy cats pause.")
    if fmt == "happywan":
        assert "Image 1 across Shots 1–3: LEO" in actual
        assert "Image 2 wherever visible: MILO" in actual
        assert "Image 3 shows the cart." in actual
        videoformats.validate_happywan(actual, result["refs"], 2000)
    else:
        assert "<Subject 4> from <Picture 2>: MILO" in actual
        assert "<Subject 3> from <Picture 1>: LEO" in actual
        assert "<Subject 4> (appears in [Shot 1]): fully_preserved" in actual
        assert "<Subject 1>: fully_preserved - Keep the cart." in actual
        assert "change the face" not in actual


@pytest.mark.parametrize("fmt", ["happywan", "h3_official"])
def test_grid_is_still_one_reference(fmt):
    text = ("Reference media:\nImage 1 provides a nine-panel grid.\nStory and camera:\nRun.\nShots:\n[Shot 1] 0–2 s | Run.\nSound:\nWind.\nMusic: None" if fmt == "happywan" else
            "subject_definitions:\n<Subject 1> is the nine-panel grid from <Picture 1>.\nsummary:\nRun.\nretention_analysis:\nUse panels in order.\ndetailed_description:\n[Shot 1] Run.")
    result = build(fmt, text, {"milo":"图片1","leo":"图片1"}, grid=True)
    assert len(result["refs"]) == 1 and "nine-panel grid" in result["txt"]
    assert result["txt"].count(fixedvideo.MATCH) == 2
    assert "Image 2" not in result["txt"] and "<Picture 2>" not in result["txt"]


def test_single_role_and_custom_project_short_text():
    std = {"roles":{"leo":dict(video_en="LEO, the project tabby.")}}
    rules = fixedvideo.rules(std, {"leo":"图片1"})
    out = fixedvideo.apply(HAPPY, rules, "happywan")
    assert "LEO, the project tabby." in out
    assert fixedvideo.PAIR not in out
    assert fixedvideo.apply(HAPPY, [], "happywan") == HAPPY
    owner = fixedvideo.remake_rules(STANDARD, [dict(name="女主人", category="added_role")])
    assert "outfit specified for this scene" in owner[0]["text"]
    assert fixedvideo.remake_rules(STANDARD, [dict(name="MILO", category="prop")]) == []
    with pytest.raises(ValueError, match="身份"):
        fixedvideo.remake_rules(STANDARD, [dict(name="LEO", category="character", sha256="orange")])


@pytest.mark.parametrize("role,identity,prop", [
    ("milo", "MILO", "MILO's short putter"),
    ("leo", "LEO", "LEO’s single pure-white practice ball"),
    ("woman", "the cats' owner", "the owner's outfit"),
    ("woman", "the slim young adult woman", "the woman’s outfit"),
])
def test_h3_role_does_not_replace_its_possessions(role, identity, prop):
    item = f"<Subject 6> is {prop} from <Picture 3>."
    note = "<Subject 6>: partially_preserved - Keep the visible details."
    text = H3.replace("<Subject 4> is MILO, a pink cat from <Picture 2>.",
                      f"<Subject 4> is {identity} from <Picture 2>.").replace(
                          "<Subject 1> is a cart from <Picture 3>.", item).replace(
                          "<Subject 1>: fully_preserved - Keep the cart.", note)
    out = build("h3_official", text, {role: "图片2"})["txt"]
    assert item in out.splitlines() and note in out.splitlines()
    assert f"<Subject 4> from <Picture 2>: {fixedvideo.description(role, STANDARD['roles'][role])}" in out
    assert out.partition("detailed_description:")[2] == text.partition("detailed_description:")[2]


def test_h3_preserves_separate_outfit_and_combined_reference():
    owner = "<Subject 4> is the woman from <Picture 2> wearing the outfit from <Picture 3>."
    outfit = "<Subject 1> is the woman's outfit from <Picture 3>, worn by the owner in <Picture 2>."
    text = H3.replace("<Subject 4> is MILO, a pink cat from <Picture 2>.", owner).replace(
        "<Subject 1> is a cart from <Picture 3>.", outfit)
    out = build("h3_official", text, {"woman": "图片2"})["txt"]
    assert outfit in out.splitlines()
    assert owner + " " + fixedvideo.description("woman", {}) in out


def test_remake_first_write_edits_and_swapped_pictures(tmp_path, monkeypatch):
    store = RemakeStore(tmp_path)
    state = dict(projectName="PUGGY ROOM",backgroundDescriptions={"S01":{"source":"all-frames"}},
                 assets=[dict(id=name, category="character", title=name, actionMode="replace", segments=["S01"],
                              boundAssetName=name, promptDesc="obsolete yellow short-sleeved T-shirt")
                         for name in ("MILO", "LEO")])
    calls = []
    def writer(state, seg, bindings, kept):
        calls.append([b["promptDesc"] for b in bindings])
        return H3.replace("<Subject 4>", "<Subject 1>").replace("<Subject 3>", "<Subject 2>").replace(
            "<Subject 1> is a cart from <Picture 3>.","")
    monkeypatch.setattr(store, "_write_segment_prompt_with_model", writer)
    entry = store._build_single_segment_prompt(state, dict(id="S01",duration=5))
    assert len(calls) == 1 and all("exactly" in s and "obsolete" not in s for s in calls[0])
    txt = entry["promptText"]
    assert "<Subject 1> from <Picture 1>: MILO" in txt
    assert "<Subject 2> from <Picture 2>: LEO" in txt
    assert "pink cat" not in txt and "red cat" not in txt
    assert store._bind_prompt(state, entry, txt) == entry
    edited = store._bind_prompt(state, entry, txt.replace("The muddy cats run.", "Both cats jump."))
    assert edited["promptText"] == txt.replace("The muddy cats run.", "Both cats jump.")
    # Use the existing remake audio formatter as the baseline, including its header newline.
    baseline_audio = officialh3.audio_sections(officialh3.set_audio(H3, {"bgm": False}, False))
    assert officialh3.audio_sections(edited["promptText"]) == baseline_audio
    assert baseline_audio.partition("non_diegetic_music:")[2].strip() == "N/A"


@pytest.mark.parametrize("scope", [
    "throughout Shots 1–5, 7–9, 11–13, 15–16, and 18–20",
    "in Shots 1–3 and 7–10",
    "for Shot 4",
    "throughout Shots 1–4, 6, and 10 (and his captured photo in Shots 8–10)",
    "throughout the segment",
    "across Shots 1, 2, 4, and 5",
    "in Shots 1, 3–5 & 8–12",
    "for [Shot 1] and [Shot 3]",
    "during Shots 1 through 3, 5 and 8 to 10",
    "only in Shots 2–4, 6 and 8",
])
def test_happy_preserves_whole_scope_and_dependencies(scope):
    owner = ("Image 3 defines the woman's fixed face, fair skin, and long wavy hair in Shots 1, 4, and 7. "
             "Ignore the studio outfit; use her commute outfit from Image 8 and tote bag from Image 4.")
    text = HAPPY.replace("Image 2 defines MILO, a pink cat.",
                         f"Image 2 defines MILO {scope}: a pear-shaped orange tabby with amber eyes. "
                         "Ignore the clean fur; here MILO is dusted with dirt and crushed green leaves.").replace(
                             "Image 3 shows the cart.", owner)
    actual = build("happywan", text, {"milo":"图片2","woman":"图片3"})["txt"]
    assert f"Image 2 {scope}: MILO" in actual
    assert "dusted with dirt and crushed green leaves" in actual
    assert "in Shots 1, 4, and 7" in actual
    assert "use her commute outfit from Image 8 and tote bag from Image 4" in actual
    assert "amber eyes" not in actual and "fair skin" not in actual


def test_happy_preserves_secondary_uses_and_prop_limits():
    text = HAPPY.replace("LEO across Shots 1–3: a red cat.", (
        "LEO, a lean tabby with green eyes, with no harness or scarf around his neck. "
        "Use for LEO in Shots 1–4 and 6–12; ignore the neutral pose, adapting his pie-hugging grip."))
    out = build("happywan", text, {"leo":"图片1"})["txt"]
    for phrase in ("no harness or scarf around his neck", "in Shots 1–4 and 6–12", "pie-hugging grip"):
        assert phrase in out
    assert "green eyes" not in out


def test_happy_grid_removes_only_static_role_descriptions():
    reference = ('Image 1 defines the characters and props across Shots 1–6. The 9-panel grid supplies states only. '
                 'It defines MILO (a normal house-cat-sized, clearly obese orange tabby with amber eyes) and '
                 "LEO (a normal house-cat-sized, lean brown-grey tabby with green eyes). "
                 "Both cats share normal house-cat size and similar standing height, with MILO's round torso "
                 "about twice as wide as slim LEO's. "
                 'It also defines the pogo stick (with a "$5" price tag), the duck and its scarf (worn solely by the duck).')
    text = "Reference media:\n" + reference + "\nStory and camera:" + HAPPY.partition("Story and camera:")[2]
    out = build("happywan", text, {"leo":"图片1","milo":"图片1"}, grid=True)["txt"]
    assert "amber eyes" not in out and "green eyes" not in out
    assert out.count("twice as wide") == 1
    assert "9-panel grid" in out and "across Shots 1–6" in out and reference.partition("It also")[2] in out
    assert videoformats.media_labels(out) == ["Image 1"]


@pytest.mark.parametrize("state", [
    "In this segment he is soaking wet, with one wet dried shrimp stuck to the top of his head.",
    "He is dripping, with one broad green leaf resting on his head.",
    'In this segment he wears a red helmet with white "01" on the forehead.',
    "In [Shot 3] the hood gets caught on the branch.",
])
def test_h3_retains_changes_and_scope_even_with_indented_heading(state):
    text = H3.replace("a pink cat from <Picture 2>.", "a tabby with amber eyes from <Picture 2>. " + state)
    out = build("h3_official", text.replace("detailed_description:", " detailed_description:"), {"milo":"图片2"})["txt"]
    assert state in out and "amber eyes" not in out
    assert "<Subject 4> (appears in [Shot 1]): fully_preserved" in out
    assert out.partition("detailed_description:")[2] == text.partition("detailed_description:")[2]


def test_grid_subjects_keep_their_own_temporary_equipment_and_outfits():
    text = H3.replace("MILO, a pink cat from <Picture 2>.", (
        "MILO from <Picture 1>, a normal house-cat-sized orange tabby with a round face, amber eyes, "
        "furry paws (temporarily smudged with wet clay), wearing a yellow hard hat and a cropped yellow hoodie."))
    text = text.replace("LEO, a red cat from <Picture 1>.", (
        "the young adult woman from <Picture 1>, with fair skin, slim build, wearing a sage-green top and jeans."))
    text = text.replace("<Subject 1> is a cart from <Picture 3>.", "<Subject 1> is a cart from <Picture 1>.")
    out = build("h3_official", text, {"milo":"图片1", "woman":"图片1"}, grid=True)["txt"]
    milo, owner, cart = out.splitlines()[1:4]
    assert "temporarily smudged with wet clay" in milo and "yellow hard hat" in milo
    assert "sage-green top and jeans" in owner and "yellow hard hat" not in owner
    assert "amber eyes" not in out and "fair skin" not in out
    assert out.count(fixedvideo.MATCH) == 1 and "<Picture 2>" not in out
    assert cart == "<Subject 1> is a cart from <Picture 1>."


@pytest.mark.parametrize("fmt,source", [("h3_official", H3), ("happywan", HAPPY)])
def test_fixed_feature_cleanup_keeps_performance_other_subjects_and_sound(fmt, source):
    line = ("MILO narrows his amber eyes, his chubby cheeks quivering. LEO's green eyes widen. "
            'The dog closes its green eyes. The sign reads "MILO has amber eyes". '
            "The boy turns his round face toward MILO. MILO holds a pink nose sticker.")
    text = source.replace("The muddy cats run.", line).replace("Footsteps.", "MILO sings about his amber eyes.")
    out = build(fmt, text, {"milo":"图片2","leo":"图片1"})["txt"]
    assert "MILO narrows his eyes, his cheeks quivering. LEO's eyes widen." in out
    assert line.partition("widen. ")[2] in out
    assert out.endswith(text[text.index("MILO sings"):])


def test_remake_repeat_identity_requires_same_actual_source():
    bindings = [dict(name="MILO", category="character", imageUrl="/api/blob/orange") for _ in range(2)]
    fixed = fixedvideo.remake_rules(STANDARD, bindings)
    text = H3.replace("<Subject 3> is LEO, a red cat", "<Subject 3> is MILO, a tabby").replace(
        "The muddy cats run.", "<Subject 4> turns. <Subject 3> jumps.")
    out = fixedvideo.apply(text, fixed, "h3_official")
    assert "<Subject 4> from <Picture 2>: MILO" in out and "<Subject 3> from <Picture 1>: MILO" in out
    assert "<Subject 4> turns. <Subject 3> jumps." in out and out.count(fixedvideo.MATCH) == 1
    assert fixedvideo.apply(out, fixed, "h3_official") == out
    with pytest.raises(ValueError, match="身份图"):
        fixedvideo.remake_rules(STANDARD, [bindings[0], dict(bindings[1], imageUrl="/api/blob/other")])


@pytest.mark.parametrize("fmt,source", [("h3_official", H3), ("happywan", HAPPY)])
def test_named_repair_changes_only_the_edited_sentence_in_both_stages(fmt, source):
    from workbench.segmentintake import edit_shot
    fixed = fixedvideo.rules(STANDARD, {"milo":"图片2","leo":"图片1"})
    refs = [dict(label=f"图片{n}",kind="image", assetVersionId=str(n)) for n in (1,2,3)]
    scaffold = dict(refs=refs, fixedRoles=fixed, prompt_format=fmt)
    second = "[Shot 2] " + ("2–3 s | " if fmt == "happywan" else "")
    legacy = source.replace("The muddy cats run.", "LEO's green eyes close.\n" + second + "MILO runs.")
    baseline = dict(txt=legacy, refs=refs, prompt_format=fmt)
    replacement = 'MILO narrows his amber eyes and jumps.'
    edit = dict(shotId="B",before="MILO runs.",after=replacement)
    revised = edit_shot(legacy, [dict(id="A"),dict(id="B")], ["B"], [edit], fixed=fixed)
    target = legacy.replace("MILO runs.", "MILO narrows his eyes and jumps.")
    assert revised == target
    assert assemble(dict(baseline,txt=revised),scaffold,previous=baseline)["txt"] == target
    bound = assemble(baseline,scaffold)["txt"].replace("LEO's eyes close.", "LEO's green eyes close.")
    revised12 = apply_shot_edits(bound,[dict(shot=2,before=edit["before"],after=replacement)])
    assert revised12 == bound.replace("MILO runs.", "MILO narrows his eyes and jumps.")
    assert apply_shot_edits(legacy,[dict(shot=2,before=edit["before"],after=replacement)]) == legacy.replace(
        "MILO runs.",replacement)


def test_preserve_independent_h3_state_source_and_retention_timing():
    text = H3.replace("a pink cat from <Picture 2>.", (
        "a tabby with amber eyes from <Picture 2>. <Picture 4> supplies the honey coating on his left paw in [Shot 1]."
    )).replace("change the face.", "amber eyes are retained; his paw touches honey during [Shot 1].")
    roles = fixedvideo.rules(STANDARD, {"milo":"图片2"})
    output = fixedvideo.apply(text,roles,"h3_official")
    assert output.count("[Shot 1]") == text.count("[Shot 1]")
    assert "<Picture 4> supplies the honey coating on his left paw in [Shot 1]." in output
    assert "his paw touches honey during [Shot 1]." in output
    assert "amber eyes" not in output
    assert output == fixedvideo.apply(output,roles,"h3_official")


@pytest.mark.parametrize("source,phrase", [
    ("MILO from <Picture 2> (a tabby with amber eyes, pink nose, white lettering) "
     "in the wet-fur state of <Picture 3> (ears wet, cheeks clumped).", "ears wet, cheeks clumped"),
    ("MILO, whose identity comes from <Picture 2> and whose temporary helmet comes from <Picture 3>: "
     'a normal house-cat-sized tabby with amber eyes; the helmet shows "01".', 'the helmet shows "01"'),
    ("MILO from <Picture 2>, a tabby with amber eyes, shown in <Picture 3> wrapped "
     'in striped fabric as a "cat roll" wearing brass goggles.', 'wrapped in striped fabric as a "cat roll"'),
])
def test_h3_mixed_state_keeps_what_the_second_image_is_for(source, phrase):
    text = H3.replace("MILO, a pink cat from <Picture 2>.", source)
    out = build("h3_official", text, {"milo":"图片2"})["txt"]
    identity = out.splitlines()[1]
    assert "amber eyes" not in identity and "pink nose" not in identity
    assert "<Picture 3>" in identity and phrase in identity
    assert identity.count("<Subject 4>") == 1 and identity.count("(") == identity.count(")")


def test_happy_references_include_explicit_photo_and_other_media_scope():
    line = ("Image 2 defines MILO in Shots 1–3 and 7–10: a tabby with amber eyes; "
            "in Shots 4–6 only his photo on the card from Image 3 is visible.")
    text = HAPPY.replace("Image 2 defines MILO, a pink cat.", line)
    out = build("happywan", text, {"milo":"图片2"})["txt"]
    assert "in Shots 1–3 and 7–10" in out
    assert line.partition("; ")[2] in out and "amber eyes" not in out


def test_h3_preserve_original_use_if_the_only_mention_is_on_a_prop():
    prop = "<Subject 4> is a tote bag printed with MILO from <Picture 2>."
    text = H3.replace("<Subject 4> is MILO, a pink cat from <Picture 2>.", prop)
    out = build("h3_official",text,{"milo":"图片2"})["txt"]
    assert prop in out and "<Subject 4> (appears in [Shot 1]): partially_preserved" in out
    assert out.count(fixedvideo.MATCH) == 1


def test_no_rewriting_unbound_actors_or_quoted_eye_color():
    content = ('MILO looks at a toy with green eyes. A fox turns his round face. '
               'The caption reads "MILO narrows his amber eyes". <d>MILO has amber eyes</d> '
               "A plush duck with green eyes falls.")
    text = HAPPY.replace("The muddy cats run.", content)
    assert content in build("happywan", text, {"milo":"图片2"})["txt"]


def test_keep_eye_and_cheek_performance_without_redefining_the_face():
    original = ("MILO looks into the phone lens with wide, indignant amber eyes and kicks. "
                "LEO freezes, green eyes flying wide. MILO narrows his left amber eye. "
                "LEO carries the duck with green eyes. The boy blinks his green eyes.")
    expected = ("MILO looks into the phone lens with wide, indignant eyes and kicks. "
                "LEO freezes, eyes flying wide. MILO narrows his left eye. "
                "LEO carries the duck with green eyes. The boy blinks his green eyes.")
    out = build("happywan", HAPPY.replace("The muddy cats run.", original), {"milo":"图片2","leo":"图片1"})
    assert expected in out["txt"]


def test_no_color_in_goggle_state_or_affected_h3_retention():
    line = "MILO from <Picture 2>, a tabby in brass goggles from <Picture 3> leaving his amber eyes visible."
    text = H3.replace("MILO, a pink cat from <Picture 2>.", line)
    text = text.replace("change the face.", "brass goggles leave his right amber eye visible.")
    out = build("h3_official",text,{"milo":"图片2"})["txt"]
    assert "brass goggles from <Picture 3> leaving his eyes visible." in out
    assert "brass goggles leave his right eye visible." in out
    assert "amber eye" not in out


def test_fronted_motion_and_obscured_eye_stay_assigned_to_the_right_subject():
    text = H3.replace("The muddy cats run.",
        "<Subject 4> grips the handle. Looking straight into the lens, he puffs his round cheeks. "
        "Only the left amber eye of <Subject 4> is visible. "
        "The green eyes of <Subject 1> are decals.")
    out = build("h3_official",text,{"milo":"图片2"})["txt"]
    assert "he puffs his cheeks." in out and "Only the left eye of <Subject 4> is visible." in out
    assert "The green eyes of <Subject 1> are decals." in out


def test_owner_is_not_a_possession_but_her_costume_is():
    text = H3.replace("MILO, a pink cat from <Picture 2>.",
        "MILO's owner from <Picture 2>, a young woman with fair skin. Her outfit comes from <Subject 1>.")
    text = text.replace("a cart", "the owner's outfit")
    out = build("h3_official",text,{"woman":"图片2"})["txt"]
    assert "<Subject 4> from <Picture 2>: The female owner." in out
    assert "Her outfit comes from <Subject 1>." in out
    assert "<Subject 1> is the owner's outfit from <Picture 3>." in out
    assert "<Subject 5>" not in out


def test_remake_uses_the_bound_actor_over_an_unnamed_draft_character():
    roles = fixedvideo.remake_rules(STANDARD, [dict(category="added_role", name="女主人")])
    text = H3.replace("<Subject 1> is a cart from <Picture 3>.", "<Subject 1>: a tabby cat, defined by <Picture 1>.")
    out = fixedvideo.apply(text,roles,"h3_official")
    assert "<Subject 1> from <Picture 1>: The female owner." in out
    assert "a tabby cat" not in out and "is MILO, a pink cat" in out
    assert fixedvideo.apply(out,roles,"h3_official") == out


@pytest.mark.parametrize("fmt,source", [("h3_official", H3), ("happywan", HAPPY)])
def test_preserves_visible_text_and_unfamiliar_scene_change(fmt,source):
    state = 'For this scene only, a kite string loops around his left paw. The pennant reads "GO".'
    description = 'a tabby with amber eyes and white “MILO” lettering on the chest. ' + state
    text = source.replace("a pink cat from <Picture 2>.", "from <Picture 2>, " + description).replace(
        "a pink cat.", description)
    output = build(fmt,text,{"milo":"图片2"})["txt"]
    assert state in output and "“MILO”" in output and "amber eyes" not in output


def test_keep_each_mark_on_its_own_garment_with_a_shared_caption():
    desc = ('MILO, whose identity comes from <Picture 2> and whose styling comes from <Picture 3>: '
            'a normal house-cat-sized tabby with amber eyes, wearing a hoodie with white "MILO" lettering '
            'on the chest, a light-blue ruffled bib with white "MILO" lettering, a teddy-bear patch and '
            'two orange hearts tied over the hoodie.')
    out = build("h3_official",H3.replace("MILO, a pink cat from <Picture 2>.",desc),{"milo":"图片2"})["txt"]
    assert out.count('"MILO"') == 2 and "amber eyes" not in out
    assert 'light-blue ruffled bib with white "MILO" lettering, a teddy-bear patch' in out
    leo = H3.replace("a red cat", 'a tabby wearing a blue shirt reading "LEO" in white')
    assert '"LEO"' in build("h3_official",leo,{"leo":"图片1"})["txt"]


def test_rebinding_an_existing_standard_still_uses_the_current_image_number():
    old = build("h3_official",H3,{"milo":"图片2","leo":"图片1"})["txt"]
    out = build("h3_official",old,{"milo":"图片1","leo":"图片2"})["txt"]
    assert "<Subject 4> from <Picture 1>: MILO" in out
    assert "<Subject 3> from <Picture 2>: LEO" in out
    assert out.partition("detailed_description:")[2] == old.partition("detailed_description:")[2]


def test_happy_swapped_identity_lines_keep_the_actors_own_scope_and_outfit_use():
    text = HAPPY.replace("a red cat.", "a lean tabby. LEO carries the duck.").replace(
        "Image 2 defines MILO, a pink cat.", "Image 2 defines MILO for Shot 4: an orange tabby. MILO rides the cart.")
    previous = build("happywan",text,{"milo":"图片2","leo":"图片1"})["txt"]
    for source in (text,previous):
        out = build("happywan",source,{"milo":"图片1","leo":"图片2"})["txt"]
        first, second, prop = out.splitlines()[1:4]
        assert first.startswith("Image 1 for Shot 4: MILO") and "MILO rides the cart." in first
        assert second.startswith("Image 2 across Shots 1–3: LEO") and "LEO carries the duck." in second
        assert prop == "Image 3 shows the cart." and out.count(fixedvideo.MATCH) == 2


def test_grid_repair_uses_existing_identity_even_when_only_the_panels_are_named():
    text = ("subject_definitions:\n<Picture 1> supplies keyframes in a nine-panel grid.\nsummary:\nMILO runs.\n"
            "retention_analysis:\nUse the panels in order.\ndetailed_description:\n[Shot 1] MILO jumps.")
    fixed = fixedvideo.rules(STANDARD, {"milo":"图片1"}, grid=True)
    initial = fixedvideo.apply(text,fixed,"h3_official")
    revised = apply_shot_edits(initial,[dict(shot=1,before="MILO jumps.",after="MILO closes his amber eyes.")])
    assert revised == initial.replace("MILO jumps.", "MILO closes his eyes.")
    old = initial.replace("summary:", "<Subject 4> is MILO from <Picture 1>, a tabby with amber eyes.\nsummary:")
    upgraded = fixedvideo.apply(old,fixed,"h3_official")
    assert upgraded.count(fixedvideo.MATCH) == 1
    assert "Use the panels in order." in upgraded and "amber eyes" not in upgraded
    assert fixedvideo.apply(upgraded,fixed,"h3_official") == upgraded


@pytest.mark.parametrize("profile", ["h3", "happywan"])
def test_actual_segment_writer_freezes_the_identity_before_review_and_reuses_it(tmp_path, profile):
    from helpers import Env
    from workbench.executors.fake import draft, sections

    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode(config="puggy", spec_overrides=dict(
        videoChannel="none", videoProfileId=profile, skipVideoGeneration=True))
    env.adopt_story(eid)
    env.script(eid)
    portrait = wb.use_fixed_role(eid, "milo", "milo-original")["versionId"]
    wb.set_role_baseline(eid, "milo", portrait, command_id="identity")
    plan = env.plan86({"G01":[3000,2000]})
    for shot in plan["shots"]:
        shot.update(visibleRoles=["milo"], propStates={})
    env.save_adopt(eid, "plan", plan)
    wb.set_cast(eid, "G01", "milo", "ok", portrait)
    wb.open_stage(eid,"prompts")
    calls_before_prompts = len(env.codex.calls)
    seen = []

    def write(req):
        seen.append(req.run_id)
        packet = json.loads(sections(req.prompt)["prompt_scaffold"])["G01"]
        assert fixedvideo.WRITER in req.prompt
        assert [r["assetVersionId"] for r in packet["refs"]] == [portrait]
        assert [(r["label"],r["role"]) for r in packet["fixedRoles"]] == [("图片1","milo")]
        if profile == "happywan":
            text = ("Reference media:\nImage 1 defines MILO throughout Shots 1 and 2: a cat with amber eyes.\n"
                    "Story and camera:\nMILO jumps.\nShots:\n[Shot 1] 0–3 s | MILO narrows his amber eyes.\n"
                    "[Shot 2] 3–5 s | MILO jumps.\nSound:\nFootsteps.\nMusic: None")
        else:
            text = ("subject_definitions:\n<Subject 2> is MILO from <Picture 1>, a cat with amber eyes.\n"
                    "summary:\nMILO jumps.\nretention_analysis:\n<Subject 2> (appears in [Shot 1] and [Shot 2]): "
                    "fully_preserved - fixed identity.\ndetailed_description:\n"
                    "[Shot 1] <Subject 2> narrows his amber eyes.\n[Shot 2] <Subject 2> jumps.\n"
                    "overall_soundscape:\nFootsteps.\nnon_diegetic_music: N/A")
        return draft(req,segments=json.dumps({"G01":dict(txt=text,sound={})}))

    env.codex.script = [write]
    job = wb.create_task(eid, "prompts", "逐段起草", prompt_images=False, executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    with env.db() as db:
        run = db.execute("SELECT status,diagnostic FROM run WHERE id=?",(job["runId"],)).fetchone()
        assert run["status"] == "succeeded", run["diagnostic"]
    version, = env.art(eid,"prompts")["versions"]
    delivered = wb._continuous_version(version["id"])["segments"]["G01"]
    text = delivered["txt"]
    assert [ref["assetVersionId"] for ref in delivered["refs"]] == [portrait]
    assert text.count(fixedvideo.MATCH) == 1 and "amber eyes" not in text and "narrows his eyes." in text
    assert ("throughout Shots 1 and 2" if profile == "happywan" else "appears in [Shot 1] and [Shot 2]") in text
    assert "Footsteps." in text
    env.drain(job["runId"])
    assert len(seen) == 1 and not env.images.sent and len(env.art(eid,"prompts")["versions"]) == 1

    from workbench.executors.base import ExecOutcome
    target = plan["shots"][1]["id"]
    actor = "MILO" if profile == "happywan" else "<Subject 2>"

    def revise(req):
        assert fixedvideo.REVISION_WRITER in req.prompt
        assert fixedvideo.WRITER not in req.prompt
        seen.append(req.run_id)
        return ExecOutcome(True,structured=dict(edits=[dict(
            shotId=target, before=f"{actor} jumps.", after=f"{actor} closes his amber eyes and ducks.")]))

    env.codex.script = [revise]
    repair = wb.create_task(eid,"prompts",f"只改 {target} 的动作",base_version_id=version["id"],
                            prompt_segments=["G01"],prompt_images=False,executor={"create":{"provider":"codex"}})
    env.drain(repair["runId"])
    with env.db() as db:
        run = db.execute("SELECT status,diagnostic FROM run WHERE id=?",(repair["runId"],)).fetchone()
        assert run["status"] == "succeeded", run["diagnostic"]
    first, second = env.art(eid,"prompts")["versions"]
    assert first["id"] == version["id"] and len(seen) == 2
    assert [r.run_id for r in env.codex.calls[calls_before_prompts:]] == seen
    prefix = "[Shot 2] 3–5 s | " if profile == "happywan" else "[Shot 2] "
    expected = text.replace(f"{prefix}{actor} jumps.", f"{prefix}{actor} closes his eyes and ducks.")
    assert expected != text and second["content"]["segments"]["G01"] == dict(delivered,txt=expected)
    assert not env.images.sent
