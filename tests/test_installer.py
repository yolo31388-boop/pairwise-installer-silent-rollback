import pytest
import desktop.installer as mod

CASES = [
    ("ins_semver_upgrade", (1,)),
    ("ins_elevation_abort", (1,)),
    ("ins_txn_rollback", (1,)),
    ("ins_config_migrate", (1,)),
    ("ins_launch_confirm", (1,)),
    ("ins_residue_cleanup", (1,)),
    ("load_installer", (1,)),
    ("build_installer", (1,)),
    ("render_installer", (1,)),
    ("validate_installer", (1,)),
    ("metrics_installer", (1,)),
    ("audit_installer", (1,)),
    ("fallback_installer", (1,)),
    ("determinism_installer", (1,)),
    ("replay_installer", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
