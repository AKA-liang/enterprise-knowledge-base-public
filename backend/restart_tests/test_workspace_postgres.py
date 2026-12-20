import pytest
import test_workspaces as cases


@pytest.mark.acceptance("AUTH04", "API04", "INV03", "INV10", "WF05", "RD03")
@pytest.mark.parametrize(
    "scenario",
    [value for name, value in vars(cases).items() if name.startswith("test_")],
    ids=lambda fn: fn.__name__,
)
def test_native_workspace_entry_points(postgres_runtime, scenario):
    scenario(postgres_runtime)
