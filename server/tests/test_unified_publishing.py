from workbench import publishing


def test_unified_four_platform_copy_matches_socialpublisher_standards():
    # 9:16 vertical short video: NO YouTube timestamps
    platforms = publishing.build_unified_platforms(
        "PUGGY ROOM | <MILO> Refuses to Share His New Yellow Bowl!",
        "MILO hugs his new yellow ceramic bowl while LEO plots a heist 🐱\nhttps://puggyroom.com\n#oldtag #another",
        ["orange cat", "tabby cat", "funny cats", "cat bowl", "pet comedy", "cute cats"],
        extra_fields={
            "public_topics": "PuggyRoom, MiloAndLeo, OrangeCat, FunnyCats, CatShorts",
            "facebook_topics": "PuggyRoom, MiloAndLeo, CatLovers, FunnyCats, PetComedy, ExtraIgnored",
            "instagram_topics": "PuggyRoom, MiloAndLeo, OrangeCat, TabbyCat, FunnyCats, ExtraIgnored",
            "tiktok_topics": "catsoftiktok, orangecat, funnycats",
        },
        fixed_tags=["PUGGY ROOM", "MILO", "LEO"],
        aspect_ratio="9:16",
    )
    assert set(platforms.keys()) == {"youtube", "facebook", "instagram", "tiktok"}

    # YouTube: no <>, title <= 100, #hashtags embedded at end of description, tags <= 500 official formula
    yt = platforms["youtube"]
    assert "<" not in yt["title"] and ">" not in yt["title"]
    assert len(yt["title"]) <= 100
    assert "#" in yt["description"]
    assert "Chapters:" not in yt["description"]
    assert yt["hashtags"] == ""
    assert publishing.youtube_tags_official_len([t.strip() for t in yt["tags"].split(",") if t.strip()]) <= 500

    # Facebook: pure description (no #), bare space-separated topics WITHOUT #, <= 5, no extra tags
    fb = platforms["facebook"]
    assert "#" not in fb["description"]
    assert "#" not in fb["hashtags"]
    assert 3 <= len(fb["hashtags"].split()) <= 5
    assert fb["tags"] == ""

    # Instagram: NO title, caption <= 2200, bare space-separated topics WITHOUT #, <= 5, no extra tags
    ig = platforms["instagram"]
    assert ig["title"] == ""
    assert "#" not in ig["description"]
    assert "#" not in ig["hashtags"]
    assert 3 <= len(ig["hashtags"].split()) <= 5
    assert ig["tags"] == ""

    # 16:9 widescreen long video: YouTube description MUST include chapter timestamps
    long_platforms = publishing.build_unified_platforms(
        "MILO & LEO Full Backyard Harvest Story",
        "Watch the complete story at https://puggyroom.com",
        ["orange cat", "tabby cat"],
        aspect_ratio="16:9",
        chapters=[
            {"at": "00:00", "label": "Backyard Jujube Harvest"},
            {"at": "00:45", "label": "Kitchen Dough Chaos"},
            {"at": "01:30", "label": "Golden Fried Cake Finale"},
        ],
    )
    assert "Chapters:" in long_platforms["youtube"]["description"]
    assert "00:00 Backyard Jujube Harvest" in long_platforms["youtube"]["description"]
    assert "01:30 Golden Fried Cake Finale" in long_platforms["youtube"]["description"]

    md = publishing.format_unified_platforms_markdown(long_platforms)
    for label in ("### YouTube", "### Facebook", "### Instagram", "### TikTok"):
        assert label in md


def test_normal_mode_unified_four_platform_end_to_end(tmp_path):
    from pathlib import Path
    from helpers import Env

    env = Env(tmp_path)
    wb = env.wb
    # Works generically for any project (not restricted to puggy / instrumental_v1)
    case = env.full_episode(segments={"G01": [8000], "G02": [7000]}, through_plan=True)
    eid = case["eid"]
    vid, _ = env.save_adopt(eid, "prompts", env.prompts_for(case["plan"], case["img"]["versionId"]))
    env.review_segments(vid, ["G01", "G02"])

    writer = env.role_executor(eid, "create", stage="publish")
    writer.script = [
        lambda req: dict(
            platforms=dict(
                youtube=dict(
                    title="Afu Guards the <Night> Gate!",
                    description="Afu hears a rustle at the courtyard gate and stands watch until dawn.\n\n#NightShift #BraveDog #ShortFilm",
                    tags="night shift, guard dog, courtyard story, brave dog",
                ),
                facebook=dict(
                    title="Afu's First Night Shift",
                    description="Afu takes his first night shift guarding the quiet courtyard. #ShouldBeStripped",
                    topics="#NightShift #GuardDog BraveDog CourtyardStory DogLife ExtraIgnored",
                ),
                instagram=dict(
                    description="Quiet courtyard, steady paws. Afu never blinks on his first night shift.",
                    topics="NightShift GuardDog BraveDog DogLife ShortFilm ExtraIgnored",
                ),
                tiktok=dict(
                    title="Would your dog pass this night shift test?",
                    description="Afu stands guard all night without flinching. Rate his bravery 1-10!",
                    hashtags="NightShift GuardDog BraveDog",
                    tags="night shift, guard dog, brave dog, pet story",
                ),
            ),
            music="enabled",
            suno_style="4/4, warm acoustic guitar",
            suno_exclude="vocals",
            tempoBpm=102,
            cues=[
                dict(segment="G01", at="00:00.000–00:08.000", action="轻柔吉他铺底"),
                dict(segment="G02", at="00:08.000–00:15.000", action="情绪上扬收尾"),
            ],
        )
    ]

    rid = wb.create_task(eid, "publish", "起草四平台发布文案")["runId"]
    wb.execute_run(rid)
    art = env.art(eid, "publish")
    latest = art["versions"][-1]
    wb.adopt(art["id"], latest["id"], art["adopted_version_id"], "adopt-four-platform")

    composed = wb.compose_publish(eid, latest["id"])
    assert composed["isUnifiedFourPlatform"] is True
    plats = composed["unifiedPlatforms"]
    assert "<" not in plats["youtube"]["title"] and ">" not in plats["youtube"]["title"]
    assert "#" in plats["youtube"]["description"]
    assert plats["youtube"]["hashtags"] == ""
    assert "#" not in plats["facebook"]["description"]
    assert "#" not in plats["facebook"]["hashtags"] and len(plats["facebook"]["hashtags"].split()) == 5
    assert plats["instagram"]["title"] == ""
    assert "#" not in plats["instagram"]["hashtags"] and len(plats["instagram"]["hashtags"].split()) == 5
    assert "#NightShift" in plats["tiktok"]["hashtags"]

    delivery = wb.deliver(eid, "full", "deliver-four-platform")
    assert wb.verify_delivery(delivery["deliveryId"])["ok"]
    md = (Path(delivery["path"]) / "01_发布包.md").read_text(encoding="utf-8")
    assert "## YouTube · 标题" in md
    assert "## Facebook · 话题标签（不带 #）" in md
    assert "## Instagram · 文案 Caption" in md
    assert "## TikTok · 简介" in md
