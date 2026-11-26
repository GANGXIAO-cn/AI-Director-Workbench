"""Named, project-configured character baselines. File checks make no visual quality claim."""
from pathlib import Path
import json
import re

from .db import connect, transaction, dumps
from .errors import Rejected
from .storage import sha256_bytes


def check_assets(asset_root, settings, managed=None):
    root = Path(asset_root).resolve()
    def file(rel, error):
        if not isinstance(rel, str) or Path(rel).is_absolute():
            raise Rejected(error)
        if managed:
            digest = managed["_files"].get(rel)
            if not digest:
                raise Rejected(error)
            return managed["_store"].blob_path(digest)
        path = (root/rel).resolve()
        if root not in path.parents or not path.is_file():
            raise Rejected(error)
        return path
    path = file(settings["manifest"], "缺少固定角色清单")
    try:
        raw = path.read_bytes()
        manifest = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise Rejected("固定角色清单不可读") from exc
    file(settings["series"], "缺少系列设定")
    records = manifest.get("assets") if isinstance(manifest, dict) else None
    expected = settings["roles"]
    if not isinstance(records, list) or len(records) != len(expected) or not all(isinstance(r,dict) for r in records) or {r.get("id") for r in records} != set(expected):
        raise Rejected("固定角色清单须恰好包含：" + "、".join(expected))
    voice = file(settings["voice"], "缺少固定声音设定")
    result = []
    for r in records:
        role = r["id"]
        image = file(r.get("path"), f"{role} 角色原图缺失或超出项目目录")
        if sha256_bytes(image.read_bytes()) != r.get("sha256"):
            raise Rejected(f"{role} 角色原图指纹不匹配")
        if not r.get("version"):
            raise Rejected(f"{role} 缺少版本")
        result.append({k:r.get(k) for k in ("id", "name", "path", "version", "sha256")})
    return dict(roles=result, registrySha256=sha256_bytes(raw), voiceSha256=sha256_bytes(voice.read_bytes()))


class RoleAssetMixin:
    def project_role_assets(self, project_id):
        from .sourcefiles import production
        with connect(self.db_path) as db:
            prod = production(db, project_id)
        return check_assets(prod["assetRoot"], prod["roleAssets"], prod if "_files" in prod else None) if prod.get("roleAssets") else {"roles":[]}

    def _resolve_fixed_role_id(self, db, episode_id, role_id, title="", description=""):
        """Match a role to a project fixed role strictly by id, explicit aliases, or exact character name.
        Never guess identity by scanning titles or appearance descriptions."""
        from .sourcefiles import production
        ep = self._episode_in(db, episode_id)
        prod = production(db, ep["project_id"])
        if not prod.get("roleAssets"):
            return None
        try:
            catalog = check_assets(prod["assetRoot"], prod["roleAssets"], prod if "_files" in prod else None)
        except Rejected:
            return None
        roles = catalog.get("roles") or []
        if not roles:
            return None
        norm = lambda s: re.sub(r"\s+", "", str(s or "")).lower()
        target_id = norm(role_id)
        if not target_id:
            return None

        # Collect explicit names/aliases registered in roleAssets and characterStandard.
        explicit_map = {}
        for item in roles:
            rid = item.get("id")
            if not rid:
                continue
            explicit_map[norm(rid)] = rid
            if item.get("name"):
                explicit_map.setdefault(norm(item["name"]), rid)
            for alias in item.get("aliases") or []:
                if isinstance(alias, str) and alias.strip():
                    explicit_map.setdefault(norm(alias), rid)

        source = db.execute(
            "SELECT * FROM episode_source WHERE episode_id=? AND kind='characterStandard'",
            (episode_id,),
        ).fetchone()
        if source:
            try:
                standards = json.loads(self._effective_bytes(db, episode_id, source)).get("roles", {})
            except (ValueError, TypeError, Rejected):
                standards = {}
            valid_ids = {item["id"] for item in roles if item.get("id")}
            for key, spec in standards.items():
                if key not in valid_ids or not isinstance(spec, dict):
                    continue
                if spec.get("name"):
                    explicit_map.setdefault(norm(spec["name"]), key)
                for alias in spec.get("aliases") or []:
                    if isinstance(alias, str) and alias.strip():
                        explicit_map.setdefault(norm(alias), key)

        if target_id in explicit_map:
            return explicit_map[target_id]

        # Exact-name normalization from this episode's characters artifact (e.g. legacy id='owner', name='女主人').
        art = db.execute(
            "SELECT adopted_version_id, id FROM artifact WHERE episode_id=? AND stage='characters'",
            (episode_id,),
        ).fetchone()
        ver = None
        if art and art["adopted_version_id"]:
            ver = db.execute("SELECT content FROM version WHERE id=?", (art["adopted_version_id"],)).fetchone()
        elif art:
            ver = db.execute("SELECT content FROM version WHERE artifact_id=? ORDER BY rowid DESC LIMIT 1", (art["id"],)).fetchone()
        if ver:
            try:
                data = json.loads(ver["content"])
            except (ValueError, TypeError):
                data = {}
            for ch in data.get("characters") or []:
                if isinstance(ch, dict) and norm(ch.get("id")) == target_id:
                    char_name = norm(ch.get("name"))
                    if char_name and char_name in explicit_map:
                        return explicit_map[char_name]
                    break
        return None

    def _use_fixed_role_db(self, db, episode_id, role):
        from .sourcefiles import production
        ep = self._episode_in(db, episode_id)
        prod = production(db, ep["project_id"])
        if not prod.get("roleAssets"):
            raise Rejected("本项目没有登记固定身份图")
        catalog = check_assets(prod["assetRoot"], prod["roleAssets"], prod if "_files" in prod else None)
        item = next((r for r in catalog["roles"] if r["id"] == role), None)
        if not item:
            raise Rejected("角色不在本项目固定身份清单内")
        old = db.execute("SELECT asset_version_id FROM fixed_role_asset WHERE episode_id=? AND role=? AND sha256=?",
                         (episode_id,role,item["sha256"])).fetchone()
        if old:
            return dict(versionId=old[0],sha256=item["sha256"])
        image = (prod["_store"].read_blob(item["sha256"]) if "_files" in prod else
                 (Path(prod["assetRoot"])/item["path"]).read_bytes())
        if sha256_bytes(image) != item["sha256"]:
            raise Rejected("登记时原图已变化，请重新检测")
        asset = self.register_asset(ep["project_id"], item.get("name") or role, image, "identity", episode_id=episode_id,
                                    roles=[role], origin="fixed_role", note=dumps(dict(item,registrySha256=catalog["registrySha256"])), db=db)
        db.execute("INSERT INTO fixed_role_asset VALUES(?,?,?,?)", (episode_id,role,item["sha256"],asset["versionId"]))
        return dict(versionId=asset["versionId"],sha256=item["sha256"])

    def use_fixed_role(self, episode_id, role, command_id):
        with transaction(self.db_path) as db:
            return self._command(db,command_id,"use_fixed_role",dict(episode=episode_id,role=role),lambda:self._use_fixed_role_db(db,episode_id,role))
