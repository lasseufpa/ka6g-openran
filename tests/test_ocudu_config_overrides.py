"""OCUDU parameters written in the scenario file must actually reach the gNB.

``gnbs[].ocudu.config`` is a free-form block in OCUDU's own config vocabulary
(``cell_cfg.pdsch.max_rank``, ``cell_cfg.nof_antennas_dl``, ...) whose leaves
overwrite the values the runner would otherwise render.  What makes this worth
pinning is the indirection on the way out: BOTH deployment shapes run with
``o1.enable_ocudu_o1: true``, so the gNB does not read the YAML the runner
renders -- it reads the NRM XML seeded into the netconf datastore, which the
adapter templates back into the gNB's YAML.  A leaf written anywhere else would
be silently ignored, which is exactly what a "the throughput is still the same"
bug report looks like.

So these tests assert on the rendered datastores (both shapes) and on the
refusals: an override the datastore cannot carry must fail the render, never be
dropped.
"""

from __future__ import annotations

import pytest

from runner import addressing
from runner import config as config_mod
from runner.errors import ConfigError, RenderError
from runner.render import gnb as gnb_render
from runner.render import render_all
from runner.render.cell_overrides import apply_cell_overrides
from tests.conftest import ocudu_config, reference_config

#: The RIC endpoint the runner resolves at deploy time; only its value in the
#: rendered E2 block matters here, so any address works.
E2TERM = "10.233.21.173"

MAX_RANK = {
    "cell_cfg": {
        "nof_antennas_dl": 4,
        "pdsch": {"max_rank": 4},
        "pusch": {"max_rank": 4},
    }
}

#: The smallest datastore that still looks like the chart's: a cell extension
#: block with the pdsch container the reference XML carries and no pusch one.
CELL_XML = """\
      <NRCellDU>
        <attributes>
          <ocudu_nrcelldu_extensions>
            <ocudu_nrcelldu_base_extensions>
              <nof_antennas_dl>4</nof_antennas_dl>
              <common_scs>KHZ_30</common_scs>
            </ocudu_nrcelldu_base_extensions>
            <ocudu_nrcelldu_pdsch_extensions>
              <mcs_table>qam256</mcs_table>
            </ocudu_nrcelldu_pdsch_extensions>
          </ocudu_nrcelldu_extensions>
        </attributes>
      </NRCellDU>
"""


# --------------------------------------------------------------------------- #
# the XML projection
# --------------------------------------------------------------------------- #


def test_no_override_leaves_the_datastore_byte_identical() -> None:
    assert apply_cell_overrides(CELL_XML, None, where="test") == CELL_XML
    assert apply_cell_overrides(CELL_XML, {}, where="test") == CELL_XML
    assert apply_cell_overrides(CELL_XML, {"cell_cfg": {}}, where="test") == CELL_XML


def test_a_new_leaf_joins_its_container_at_the_container_indent() -> None:
    out = apply_cell_overrides(
        CELL_XML, {"cell_cfg": {"pdsch": {"max_rank": 4}}}, where="test"
    )
    assert (
        "              <mcs_table>qam256</mcs_table>\n"
        "              <max_rank>4</max_rank>\n"
        "            </ocudu_nrcelldu_pdsch_extensions>"
    ) in out


def test_an_existing_leaf_is_overwritten_not_duplicated() -> None:
    out = apply_cell_overrides(
        CELL_XML, {"cell_cfg": {"pdsch": {"mcs_table": "qam64"}}}, where="test"
    )
    assert "<mcs_table>qam64</mcs_table>" in out
    assert "qam256" not in out


def test_a_missing_container_is_created() -> None:
    """The reference datastore has no pusch container at all."""
    out = apply_cell_overrides(
        CELL_XML, {"cell_cfg": {"pusch": {"max_rank": 4}}}, where="test"
    )
    assert (
        "            <ocudu_nrcelldu_pusch_extensions>\n"
        "              <max_rank>4</max_rank>\n"
        "            </ocudu_nrcelldu_pusch_extensions>\n"
        "          </ocudu_nrcelldu_extensions>"
    ) in out


def test_the_base_leaves_land_in_the_base_container() -> None:
    out = apply_cell_overrides(
        CELL_XML, {"cell_cfg": {"nof_antennas_dl": 2}}, where="test"
    )
    assert "<nof_antennas_dl>2</nof_antennas_dl>" in out
    assert "<nof_antennas_dl>4</nof_antennas_dl>" not in out


def test_the_scs_is_rendered_as_the_yang_enum() -> None:
    """OCUDU's YAML says 15/30, the model says KHZ_15/KHZ_30."""
    out = apply_cell_overrides(
        CELL_XML, {"cell_cfg": {"common_scs": 15}}, where="test"
    )
    assert "<common_scs>KHZ_15</common_scs>" in out


def test_booleans_are_lowercased() -> None:
    out = apply_cell_overrides(
        CELL_XML, {"cell_cfg": {"ssb": {"ssb_block_power_dbm": True}}}, where="test"
    )
    assert "<ssb_block_power_dbm>true</ssb_block_power_dbm>" in out


def test_floats_keep_their_decimals() -> None:
    out = apply_cell_overrides(
        CELL_XML, {"cell_cfg": {"csi": {"something_ratio": 1.5}}}, where="test"
    )
    assert "<something_ratio>1.5</something_ratio>" in out


def test_an_unknown_group_is_refused_by_name() -> None:
    with pytest.raises(RenderError) as excinfo:
        apply_cell_overrides(
            CELL_XML, {"cell_cfg": {"nr_of_whatever": 1}}, where="test"
        )
    message = str(excinfo.value)
    assert "nr_of_whatever" in message
    assert "pdsch" in message  # the message lists what IS supported


def test_a_group_must_be_a_mapping_of_leaves() -> None:
    with pytest.raises(RenderError, match="must be a mapping"):
        apply_cell_overrides(CELL_XML, {"cell_cfg": {"pdsch": 4}}, where="test")


def test_a_list_leaf_is_refused() -> None:
    with pytest.raises(RenderError, match="not a scalar"):
        apply_cell_overrides(
            CELL_XML, {"cell_cfg": {"pdsch": {"rv_sequence": [0, 2, 3, 1]}}},
            where="test",
        )


def test_a_datastore_without_a_cell_refuses_the_override() -> None:
    """A CU datastore has no ocudu_nrcelldu_extensions to write into."""
    cu_cp_xml = "<ManagedElement><GNBCUCPFunction/></ManagedElement>\n"
    with pytest.raises(RenderError, match="ocudu_nrcelldu_extensions"):
        apply_cell_overrides(
            cu_cp_xml, {"cell_cfg": {"pdsch": {"max_rank": 4}}}, where="test"
        )


# --------------------------------------------------------------------------- #
# the scenario config block
# --------------------------------------------------------------------------- #


def _raw(**ocudu_extra):
    raw = reference_config()
    raw["gnbs"][0]["ocudu"] = ocudu_config(**ocudu_extra)
    return raw


def test_the_ocudu_config_block_is_parsed() -> None:
    parsed = config_mod.parse(_raw(config=MAX_RANK))
    assert parsed.gnbs[0].ocudu is not None
    assert parsed.gnbs[0].ocudu.config["cell_cfg"]["pdsch"]["max_rank"] == 4


def test_no_config_block_means_no_overrides() -> None:
    parsed = config_mod.parse(_raw())
    assert parsed.gnbs[0].ocudu is not None
    assert parsed.gnbs[0].ocudu.config == {}


def test_only_cell_cfg_is_accepted_at_the_top_level() -> None:
    with pytest.raises(ConfigError, match="unknown key"):
        config_mod.parse(_raw(config={"cu_up": {"ngu": {"bind_addr": "0.0.0.0"}}}))


@pytest.mark.parametrize(
    "leaf,owner",
    [
        ("pci", "radio.pci"),
        ("plmn", "radio.plmn"),
        ("tac", "radio.tac"),
        ("dl_arfcn", "radio.dl_arfcn"),
        ("band", "radio.band"),
        ("slicing", "radio.slices"),
    ],
)
def test_a_runner_owned_leaf_is_refused_and_redirected(leaf, owner) -> None:
    """Two sources for one leaf would fight; the radio block always wins."""
    with pytest.raises(ConfigError) as excinfo:
        config_mod.parse(_raw(config={"cell_cfg": {leaf: 1}}))
    assert owner in str(excinfo.value)


def test_cell_cfg_must_be_a_mapping() -> None:
    with pytest.raises(ConfigError, match="expected a mapping"):
        config_mod.parse(_raw(config={"cell_cfg": ["pdsch"]}))


# --------------------------------------------------------------------------- #
# end to end: both shapes render the override into the datastore
# --------------------------------------------------------------------------- #


def _plan(raw):
    return addressing.build(config_mod.parse(raw))


def test_the_monolithic_datastore_carries_the_overrides() -> None:
    plan = _plan(_raw(config=MAX_RANK))
    values = gnb_render.render(plan, plan.pairs[0])
    o1 = values["o1Config"]["o1-config.xml"]

    assert "<max_rank>4</max_rank>" in o1
    # pdsch already had a container, pusch is created for the override.
    assert "<ocudu_nrcelldu_pusch_extensions>" in o1
    assert o1.index("<max_rank>4</max_rank>") < o1.index(
        "</ocudu_nrcelldu_pdsch_extensions>"
    )


def test_the_split_du_datastore_carries_the_overrides_and_the_cus_do_not() -> None:
    raw = reference_config()
    raw["nodes"]["worker-2"] = {"cni_iface": "ens20"}
    gnb = raw["gnbs"][0]
    gnb.pop("node", None)
    gnb["split"] = "cu-du"
    gnb["nodes"] = {"cu_cp": "worker-1", "cu_up": "worker-2", "du": "worker-6"}
    gnb["ocudu"] = ocudu_config(split="cu-du", config=MAX_RANK)

    plan = _plan(raw)
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port="36421")

    du = next(text for path, text in rendered.items() if path.endswith("du-o1.xml"))
    assert du.count("<max_rank>4</max_rank>") == 2
    assert "<ocudu_nrcelldu_pusch_extensions>" in du

    for role in ("cu-cp", "cu-up"):
        cu = next(text for path, text in rendered.items() if f"{role}-o1.xml" in path)
        assert "max_rank" not in cu


def test_the_override_does_not_disturb_the_rest_of_the_datastore() -> None:
    """The other identity leaves the runner patches must survive untouched."""
    plain = gnb_render.render(_plan(_raw()), _plan(_raw()).pairs[0])
    overridden_plan = _plan(_raw(config=MAX_RANK))
    overridden = gnb_render.render(overridden_plan, overridden_plan.pairs[0])

    base = plain["o1Config"]["o1-config.xml"]
    new = overridden["o1Config"]["o1-config.xml"]
    assert len(new) > len(base)
    # Every line of the plain datastore is still there, in the same order: the
    # override adds elements, it does not rewrite the document.
    remainder = iter(new.splitlines())
    assert all(
        any(other == line for other in remainder) for line in base.splitlines()
    )
