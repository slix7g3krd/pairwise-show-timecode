import pytest
import av.showcue as mod

CASES = [
    ("cue_timecode_rate", (1,)),
    ("cue_audio_pull", (1,)),
    ("cue_show_clock", (1,)),
    ("cue_preload_generation", (1,)),
    ("cue_backup_rebuild", (1,)),
    ("cue_dropframe_continuity", (1,)),
    ("cue_show_graph", (1,)),
    ("load_showcue", (1,)),
    ("build_showcue", (1,)),
    ("render_showcue", (1,)),
    ("validate_showcue", (1,)),
    ("metrics_showcue", (1,)),
    ("audit_showcue", (1,)),
    ("fallback_showcue", (1,)),
    ("determinism_showcue", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
