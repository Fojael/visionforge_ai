from numbers import Real

from common.models import validate_versioned_config


def _is_int_in_range(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def _is_number_in_range(value, minimum, maximum):
    return (
        isinstance(value, Real)
        and not isinstance(value, bool)
        and minimum <= value <= maximum
    )


def validate_project_settings(value, version):
    validate_versioned_config(
        value,
        version,
        "settings",
        {
            1: {
                "aspect_ratio": lambda item: isinstance(item, str)
                and item in {"16:9", "9:16", "1:1", "4:3", "3:4"},
                "target_duration_seconds": lambda item: _is_int_in_range(
                    item, 1, 300
                ),
                "width": lambda item: _is_int_in_range(item, 256, 3840),
                "height": lambda item: _is_int_in_range(item, 256, 2160),
                "frame_rate": lambda item: type(item) is int
                and item in {24, 25, 30, 50, 60},
                "visual_style": lambda item: isinstance(item, str)
                and len(item) <= 160,
            }
        },
    )


def validate_scene_settings(value, version):
    validate_versioned_config(
        value,
        version,
        "settings",
        {
            1: {
                "transition": lambda item: isinstance(item, str)
                and item in {"cut", "fade", "dissolve"},
                "transition_duration_ms": lambda item: _is_int_in_range(
                    item, 0, 5000
                ),
                "visual_style": lambda item: isinstance(item, str)
                and len(item) <= 120,
                "camera_framing": lambda item: isinstance(item, str)
                and item in {"wide", "medium", "close_up", "detail"},
                "camera_angle": lambda item: isinstance(item, str)
                and item
                in {"eye_level", "high_angle", "low_angle", "overhead"},
                "composition": lambda item: isinstance(item, str)
                and len(item) <= 200,
                "lighting": lambda item: isinstance(item, str)
                and len(item) <= 160,
            }
        },
    )


def validate_prompt_parameters(value, version):
    validate_versioned_config(
        value,
        version,
        "parameters",
        {
            1: {
                "seed": lambda item: _is_int_in_range(item, 0, 2**63 - 1),
                "guidance_scale": lambda item: _is_number_in_range(item, 0, 30),
                "duration_seconds": lambda item: _is_number_in_range(item, 0.1, 30),
                "num_outputs": lambda item: _is_int_in_range(item, 1, 8),
                "width": lambda item: _is_int_in_range(item, 256, 1024)
                and item % 64 == 0,
                "height": lambda item: _is_int_in_range(item, 256, 1024)
                and item % 64 == 0,
                "steps": lambda item: _is_int_in_range(item, 1, 50),
                "provider_options": lambda item: isinstance(item, dict),
            }
        },
    )


def validate_render_settings(value, version):
    validate_versioned_config(
        value,
        version,
        "settings_snapshot",
        {
            1: {
                "container": lambda item: isinstance(item, str)
                and item in {"mp4", "mov", "webm"},
                "video_codec": lambda item: isinstance(item, str)
                and item in {"h264", "hevc", "av1"},
                "width": lambda item: _is_int_in_range(item, 256, 3840),
                "height": lambda item: _is_int_in_range(item, 256, 2160),
                "frame_rate": lambda item: type(item) is int
                and item in {24, 25, 30, 50, 60},
                "include_audio": lambda item: isinstance(item, bool),
                "include_subtitles": lambda item: isinstance(item, bool),
            }
        },
    )
