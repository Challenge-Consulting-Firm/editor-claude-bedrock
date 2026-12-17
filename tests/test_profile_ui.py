import importlib
import json
import os
import sys
import unittest
from unittest.mock import Mock, patch


LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lambda"))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

os.environ.setdefault("ENTRA_TENANT_ID", "tenant")
os.environ.setdefault("ENTRA_CLIENT_ID", "client")
os.environ.setdefault(
    "MODEL_SOURCES_JSON",
    json.dumps(
        {
            "opus": "jp.anthropic.claude-opus-4-8",
            "sonnet": "jp.anthropic.claude-sonnet-4-6",
            "haiku": "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
            "opus-5-5": "jp.anthropic.claude-opus-5-5",
            "opus-5": "global.anthropic.claude-opus-5",
        }
    ),
)


with patch("boto3.client", return_value=Mock()):
    profile_ui = importlib.import_module("profile_ui")


class FakePaginator:
    def __init__(self, profiles):
        self.profiles = profiles

    def paginate(self, **kwargs):
        return [{"inferenceProfileSummaries": self.profiles}]


class FakeBedrock:
    def __init__(self, profiles=(), tags=None):
        self.profiles = list(profiles)
        self.tags = tags or {}
        self.created = []
        self.tagged = []
        self.deleted = []

    def get_paginator(self, name):
        if name != "list_inference_profiles":
            raise AssertionError(name)
        return FakePaginator(self.profiles)

    def list_tags_for_resource(self, resourceARN):
        return {"tags": self.tags.get(resourceARN, [])}

    def create_inference_profile(self, **kwargs):
        self.created.append(kwargs)

    def tag_resource(self, **kwargs):
        self.tagged.append(kwargs)

    def delete_inference_profile(self, **kwargs):
        self.deleted.append(kwargs)


def summary(profile_id, name):
    return {
        "inferenceProfileId": profile_id,
        "inferenceProfileName": name,
        "inferenceProfileArn": f"arn:aws:bedrock:ap-northeast-1:123:application-inference-profile/{profile_id}",
    }


def tags(user, model, residency=None):
    values = [
        {"key": "user", "value": user},
        {"key": "app", "value": "claude-code"},
        {"key": "model", "value": model},
    ]
    if residency:
        values.append({"key": "residency", "value": residency})
    return values


class ProfileUiTests(unittest.TestCase):
    def setUp(self):
        setattr(profile_ui, "_account_id", "123")

    def test_existing_domestic_models_are_not_recreated_and_only_5x_are_added(self):
        profiles = [
            summary("p1", "cc-user-opus"),
            summary("p2", "cc-user-sonnet"),
            summary("p3", "cc-user-haiku"),
        ]
        fake = FakeBedrock(
            profiles,
            {
                profiles[0]["inferenceProfileArn"]: tags("user.name", "opus"),
                profiles[1]["inferenceProfileArn"]: tags("user.name", "sonnet"),
                profiles[2]["inferenceProfileArn"]: tags("user.name", "haiku"),
            },
        )
        with patch.object(profile_ui, "bedrock", fake):
            profile_ui.create_user_profiles("user.name")

        # 既存の国内3モデルは再作成されず、未保持の 5 系だけが追加される（冪等・バックフィル）。
        created = {c["tags"][2]["value"]: c for c in fake.created}
        self.assertEqual(sorted(created), ["opus-5", "opus-5-5"])

        # residency はコピー元プロファイルの接頭辞で決まる:
        #   Opus 5.5 = jp.（国内完結）/ Opus 5 = global.（国外処理）
        residency = {
            model: next(t["value"] for t in c["tags"] if t["key"] == "residency")
            for model, c in created.items()
        }
        self.assertEqual(residency, {"opus-5-5": "jp", "opus-5": "global"})

        # コピー元は model ごとのシステムプロファイル ARN（取り違えると別モデルを複製してしまう）
        self.assertTrue(
            created["opus-5-5"]["modelSource"]["copyFrom"].endswith(
                "inference-profile/jp.anthropic.claude-opus-5-5"
            )
        )
        self.assertTrue(
            created["opus-5"]["modelSource"]["copyFrom"].endswith(
                "inference-profile/global.anthropic.claude-opus-5"
            )
        )

        # residency タグ未付与の既存国内3モデルには jp を補完する
        self.assertEqual(len(fake.tagged), 3)
        self.assertTrue(all(t["tags"] == [{"key": "residency", "value": "jp"}] for t in fake.tagged))

    def test_backfill_adds_missing_models_to_all_existing_users(self):
        """全利用者バックフィル: 不足モデルだけを各利用者へ追加し、完備済みは触らない。"""
        profiles = [
            summary("a1", "cc-alice-opus"),
            summary("a2", "cc-alice-sonnet"),
            summary("a3", "cc-alice-haiku"),
            summary("b1", "cc-bob-opus"),
            summary("b2", "cc-bob-sonnet"),
            summary("b3", "cc-bob-haiku"),
            summary("b4", "cc-bob-opus-5-5"),
            summary("b5", "cc-bob-opus-5"),
        ]
        arn = lambda p: p["inferenceProfileArn"]
        fake = FakeBedrock(
            profiles,
            {
                arn(profiles[0]): tags("alice", "opus", "jp"),
                arn(profiles[1]): tags("alice", "sonnet", "jp"),
                arn(profiles[2]): tags("alice", "haiku", "jp"),
                arn(profiles[3]): tags("bob", "opus", "jp"),
                arn(profiles[4]): tags("bob", "sonnet", "jp"),
                arn(profiles[5]): tags("bob", "haiku", "jp"),
                arn(profiles[6]): tags("bob", "opus-5-5", "jp"),
                arn(profiles[7]): tags("bob", "opus-5", "global"),
            },
        )
        with patch.object(profile_ui, "bedrock", fake):
            result = profile_ui.backfill_all_users()

        # 作成は alice の不足分（opus-5 / opus-5-5）のみ。完備の bob には一切作らない。
        created_by_user = {}
        for c in fake.created:
            u = next(t["value"] for t in c["tags"] if t["key"] == "user")
            m = next(t["value"] for t in c["tags"] if t["key"] == "model")
            created_by_user.setdefault(u, []).append(m)
        self.assertEqual(sorted(created_by_user.get("alice", [])), ["opus-5", "opus-5-5"])
        self.assertNotIn("bob", created_by_user)

        # レスポンスは利用者ごとに今回追加したモデルを返す（既に最新なら空）。
        self.assertEqual(result["userCount"], 2)
        by_user = {u["user"]: u["created"] for u in result["users"]}
        self.assertEqual(by_user["alice"], ["opus-5", "opus-5-5"])
        self.assertEqual(by_user["bob"], [])

    def test_opus_5_5_is_treated_as_japan_resident(self):
        """Opus 5.5 は jp. プロファイル由来なので国内完結扱い。opus-5（global）と混同しないこと。"""
        self.assertTrue(profile_ui.is_japan_resident("opus-5-5"))
        self.assertFalse(profile_ui.is_japan_resident("opus-5"))
        # 未定義モデルは安全側（国内完結と見なさない）
        self.assertFalse(profile_ui.is_japan_resident("unknown-model"))

    def test_existing_opus_5_5_is_not_recreated(self):
        """既に opus-5-5 を持つ利用者に再実行しても重複作成しない（冪等性）。"""
        profiles = [summary("p1", "cc-user-opus-5-5")]
        fake = FakeBedrock(
            profiles,
            {profiles[0]["inferenceProfileArn"]: tags("user.name", "opus-5-5", "jp")},
        )
        with patch.object(profile_ui, "bedrock", fake):
            profile_ui.create_user_profiles("user.name")

        created_models = [c["tags"][2]["value"] for c in fake.created]
        self.assertNotIn("opus-5-5", created_models)
        # residency が正しく付いている既存分は再タグ付けしない
        self.assertEqual(fake.tagged, [])

    def test_existing_opus_5_5_with_wrong_residency_is_repaired_without_recreation(self):
        """国内モデルへ移行した既存タグがglobalでも、jpへ修復し重複を作らない。"""
        profiles = [summary("p1", "cc-user-opus-5-5")]
        fake = FakeBedrock(
            profiles,
            {profiles[0]["inferenceProfileArn"]: tags("user.name", "opus-5-5", "global")},
        )
        with patch.object(profile_ui, "bedrock", fake):
            profile_ui.create_user_profiles("user.name")

        created_models = [c["tags"][2]["value"] for c in fake.created]
        self.assertNotIn("opus-5-5", created_models)
        self.assertEqual(
            fake.tagged,
            [{"resourceARN": profiles[0]["inferenceProfileArn"], "tags": [{"key": "residency", "value": "jp"}]}],
        )

    def test_long_and_symbol_heavy_user_names_generate_valid_unique_names(self):
        first = profile_ui._profile_name("_" * 64, "opus-5", set())
        second = profile_ui._profile_name("_" * 64, "sonnet-5", {first})
        for name in (first, second):
            self.assertLessEqual(len(name), 64)
            self.assertRegex(name, r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
        self.assertNotEqual(first, second)

    def test_delete_removes_duplicate_model_profiles(self):
        profiles = [summary("p1", "cc-user-opus"), summary("p2", "cc-user-opus-copy")]
        fake = FakeBedrock(
            profiles,
            {p["inferenceProfileArn"]: tags("user.name", "opus") for p in profiles},
        )
        with patch.object(profile_ui, "bedrock", fake):
            deleted = profile_ui.delete_user_profiles("user.name")
        self.assertEqual(deleted, 2)
        self.assertEqual(len(fake.deleted), 2)

    def test_profiles_api_exposes_residency_metadata_without_breaking_models_list(self):
        """既存の models 配列を保ちつつ、UI が国内/globalを名前ではなくメタ情報で判定できること。"""
        with (
            patch.object(profile_ui, "_require_auth", return_value={"oid": "caller"}),
            patch.object(profile_ui, "collect_user_profiles", return_value={}),
        ):
            response = profile_ui.handler(
                {
                    "requestContext": {"http": {"method": "GET"}},
                    "rawPath": "/api/profiles",
                    "headers": {},
                },
                None,
            )

        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertIn("opus-5-5", body["models"])
        self.assertIn("opus-5", body["models"])
        self.assertEqual(body["modelMeta"]["opus-5-5"]["residency"], "jp")
        self.assertEqual(body["modelMeta"]["opus-5"]["residency"], "global")
        self.assertEqual(body["modelMeta"]["opus-5-5"]["source"], "jp.anthropic.claude-opus-5-5")

    def test_ui_loads_residency_metadata_before_rendering_cost(self):
        """初回表示でも global バッジが安定するよう、profiles取得後にcostを描画すること。"""
        self.assertIn("loadProfiles().then(() => loadCost());", profile_ui.INDEX_HTML)
        self.assertNotIn("loadProfiles();\n  loadCost();", profile_ui.INDEX_HTML)
        self.assertIn('return modelResidency[model] === "global";', profile_ui.INDEX_HTML)
        self.assertIn("await ensureModelResidency();", profile_ui.INDEX_HTML)

    def test_invalid_json_and_non_string_user_return_400(self):
        auth = patch.object(profile_ui, "_require_auth", return_value={"oid": "caller"})
        with auth:
            for body in ("{", "[]", '{"user": 123}'):
                response = profile_ui.handler(
                    {
                        "requestContext": {"http": {"method": "POST"}},
                        "rawPath": "/api/profiles",
                        "headers": {},
                        "body": body,
                    },
                    None,
                )
                self.assertEqual(response["statusCode"], 400)

    def test_cost_summary_includes_model_breakdown_without_changing_totals(self):
        summary = profile_ui._summarize(
            {"alice": 12.5, "bob": 4.0, "": 1.0},
            {
                "alice": {"opus-5": 10.0, "opus": 2.5},
                "bob": {"haiku": 4.0},
            },
        )
        self.assertEqual(summary["total"], 17.5)
        self.assertEqual(summary["unallocated"], 1.0)
        self.assertEqual(summary["users"][0]["user"], "alice")
        self.assertEqual(summary["users"][0]["models"][0], {"model": "opus-5", "amount": 10.0})

    def test_cost_summary_is_backward_compatible_without_model_data(self):
        summary = profile_ui._summarize({"alice": 2.0})
        self.assertEqual(summary["users"], [{"user": "alice", "amount": 2.0, "models": []}])

    def test_unsupported_method_does_not_parse_body(self):
        with patch.object(profile_ui, "_require_auth", return_value={"oid": "caller"}):
            response = profile_ui.handler(
                {
                    "requestContext": {"http": {"method": "PATCH"}},
                    "rawPath": "/api/profiles",
                    "headers": {},
                    "body": "not json",
                },
                None,
            )
        self.assertEqual(response["statusCode"], 405)


if __name__ == "__main__":
    unittest.main()
