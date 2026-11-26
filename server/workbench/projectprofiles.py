"""Apply an explicitly selected project profile without rewriting creative work."""
import json

from .custommethods import pin_at_kickoff, selection, store_selection
from .db import dumps, new_id, transaction
from .errors import Conflict, row
from .methodpack import load_config


def apply(wb, project_id, config_id, episode_id=None, command_id=None):
    config = load_config(config_id)
    payload = [project_id, config_id, episode_id]
    with transaction(wb.db_path) as db:
        def change():
            project = row(db, "SELECT * FROM project WHERE id=?", project_id)
            episode = wb._episode_in(db, episode_id, project_id) if episode_id else None
            if episode and db.execute("SELECT 1 FROM run r JOIN task t ON t.id=r.task_id "
                                      "WHERE t.episode_id=? AND r.status IN ('running','queued')", (episode_id,)).fetchone():
                raise Conflict("本集还有执行中的请求，待原请求结束后再应用项目配置")
            previous_config = load_config(project['config_id'])
            old_keys = {s['key'] for s in previous_config.get('settings', [])}
            revision = project['settings_revision'] + 1
            # Retain historical rules and unrelated custom settings.
            for key in old_keys | {s['key'] for s in config['settings']}:
                db.execute("UPDATE setting_entry SET retired_revision=? WHERE project_id=? AND key=? "
                           "AND retired_revision IS NULL", (revision, project_id, key))
            for s in config['settings']:
                db.execute("INSERT INTO setting_entry(id,project_id,setting_revision,key,category,strength,content,"
                           "source_ref,user_reason) VALUES(?,?,?,?,?,?,?,?,?)",
                           (new_id(), project_id, revision, s['key'], s['category'], s['strength'], s['content'],
                            s.get('sourceRef', ''), s.get('userReason', '')))
            db.execute("UPDATE project SET name=?,summary=?,config_id=?,settings_revision=?,spec_preset=?,"
                       "production=?,revision=revision+1 WHERE id=?",
                       (config['name'], config['summary'], config_id, revision, dumps(config['specPreset']),
                        dumps(config.get('production', {})), project_id))
            if project['config_id'] != config_id:
                for stage, paths in previous_config.get('stageMethods', {}).items():
                    titles = {f"{previous_config['name']} · {path}" for path in paths}
                    old_versions = {r['id'] for r in db.execute(
                        "SELECT v.id,m.title FROM uploaded_method_revision v JOIN uploaded_method m ON m.id=v.method_id "
                        "WHERE m.project_id=?", (project_id,)) if r['title'] in titles}
                    store_selection(db, project_id, stage, [vid for vid in selection(db, project_id, stage) if vid not in old_versions])
            methods = wb._sync_configured_methods(db, project_id, config)
            # A profile switch replaces only this project's publication defaults.
            if 'publishDefaults' in config.get('production', {}):
                db.execute("INSERT INTO app_setting VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (f'publish:{project_id}', dumps(config['production']['publishDefaults'])))
            if episode:
                _, snapshot = wb._settings(db, project_id)
                db.execute("UPDATE kickoff SET settings_revision=?,settings_snapshot=? WHERE episode_id=?",
                           (revision, dumps(snapshot), episode_id))
                db.execute("INSERT INTO episode_settings VALUES(?,?,?,?) ON CONFLICT(episode_id) DO UPDATE SET "
                           "settings_revision=excluded.settings_revision,snapshot=excluded.snapshot",
                           (episode_id, revision, dumps(snapshot), wb.clock()))
                pin_at_kickoff(db, project_id, episode_id)
                db.execute("UPDATE episode_product_rule SET minimum=? WHERE episode_id=?",
                           (config.get('production', {}).get('minimumProductPlacements', 0), episode_id))
                text = (f"本集采用“{config['name']}”的项目设定和专用创作方法。" +
                        "\n".join(s['content'] for s in config['settings'] if s['key'].startswith('marketing-')))
                wb._new_decision(db, episode_id, text, 'story', 'manual', f'profile:{config_id}', 'episode', [])
            return dict(projectId=project_id, configId=config_id, settingsRevision=revision,
                        episodeId=episode_id, methods=methods['files'])
        return wb._command(db, command_id, 'apply_project_profile', payload, change)
