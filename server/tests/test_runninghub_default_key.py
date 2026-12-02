from workbench.videoqueue import VideoQueue


def test_runninghub_default_account_selection_and_ordering(tmp_path):
    q = VideoQueue(tmp_path)
    q.account(name="H3", site="https://www.runninghub.ai", instance="default", capacity=3, key="key_h3_1111111111")
    q.account(name="企业Key", site="https://www.runninghub.ai", instance="default", capacity=10, key="key_ent_2222222222")

    initial = q.accounts()
    assert initial[0]["name"] == "H3"
    assert initial[0]["isDefault"] is True
    assert initial[1]["isDefault"] is False

    updated = q.set_default_account("企业Key")
    assert updated[0]["name"] == "企业Key"
    assert updated[0]["isDefault"] is True
    assert updated[1]["name"] == "H3"
    assert updated[1]["isDefault"] is False

    # Verify DB scheduling query puts the default account first
    with q.db() as db:
        ordered = [r["name"] for r in db.execute("SELECT name FROM account ORDER BY is_default DESC, name")]
    assert ordered == ["企业Key", "H3"]
