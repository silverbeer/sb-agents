from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def cronjob() -> dict:
    [job] = list(yaml.safe_load_all((ROOT / "k3s/motd-agent.yaml").read_text()))
    return job


def container(job: dict) -> dict:
    [c] = job["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
    return c


def test_daily_in_phoenix_and_survives_a_sleeping_mini() -> None:
    job = cronjob()
    assert job["metadata"]["name"] == "motd-agent-suggest"
    spec = job["spec"]
    assert spec["schedule"] == "0 18 * * *"
    assert spec["timeZone"] == "America/Phoenix"
    assert spec["startingDeadlineSeconds"] == 21600
    assert spec["concurrencyPolicy"] == "Forbid"
    assert spec["jobTemplate"]["spec"]["backoffLimit"] == 0  # never post twice
    assert spec["jobTemplate"]["spec"]["activeDeadlineSeconds"] == 600


def test_command_window_and_secrets_by_reference() -> None:
    c = container(cronjob())
    assert c["command"] == ["motd-agent", "suggest", "--tournament", "9"]
    assert c["image"] == "sb-agents:IMAGE_TAG"
    env = {e["name"]: e.get("value") for e in c["env"]}
    assert (env["MOTD_ACTIVE_FROM"], env["MOTD_ACTIVE_TO"]) == ("2026-12-01", "2026-12-12")
    assert all("TOKEN" not in k and "KEY" not in k for k in env)
    assert {"secretRef": {"name": "motw-agent"}} in c["envFrom"]
    assert {"secretRef": {"name": "motd-writer"}} in c["envFrom"]
    assert {"configMapRef": {"name": "motd-agent"}} in c["envFrom"]
    assert {"secretRef": {"name": "sb-notify", "optional": True}} in c["envFrom"]


def test_deploy_wires_the_token_and_gates_the_cronjob_on_its_configmap() -> None:
    deploy = (ROOT / "k3s/deploy.sh").read_text()
    assert "bash k3s/motd-token.sh" in deploy
    assert "get configmap motd-agent" in deploy and "k3s/motd-agent.yaml" in deploy
    token = (ROOT / "k3s/motd-token.sh").read_text()
    assert 'REF="op://agents/mt-motd-agent/token"' in token
    assert '"name": "motd-writer"' in token and '"MT_MOTD_TOKEN"' in token


def test_sb_support_starts_without_the_motd_secret() -> None:
    deploy = yaml.safe_load((ROOT / "k3s/sb-support.yaml").read_text().split("\n---\n")[0])
    [c] = deploy["spec"]["template"]["spec"]["containers"]
    [token] = [e for e in c["env"] if e["name"] == "MT_MOTD_TOKEN"]
    assert token["valueFrom"]["secretKeyRef"] == {
        "name": "motd-writer",
        "key": "MT_MOTD_TOKEN",
        "optional": True,
    }
    assert {"configMapRef": {"name": "motd-agent", "optional": True}} in c["envFrom"]
