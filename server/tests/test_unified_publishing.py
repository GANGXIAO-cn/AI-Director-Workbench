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
