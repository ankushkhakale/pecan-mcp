"""Safe complete-file manifest parsing and allowlisted XML summaries."""

import csv
from pathlib import Path

import pytest

from pecan_mcp.configs import MAX_CONFIG_BYTES, extract_config_summary
from pecan_mcp.parsers import MAX_MANIFEST_BYTES, parse_runs_manifest

DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>'
MANIFEST_HEADER = "run_id,site_id,ens_num,pft_name,trait,quantile,type"
EMPTY_SUMMARY = {
    "model_id": None,
    "model_type": None,
    "site_id": None,
    "site_name": None,
    "pfts": [],
    "ensemble_size": None,
    "ensemble_variable": None,
    "start_date": None,
    "end_date": None,
    "host_name": None,
    "nc_varfile_mode": None,
}


def assert_invalid_manifest(text):
    result = parse_runs_manifest(text)
    assert result["manifest_runs"] == []
    assert result["manifest_run_count"] == 0
    assert result["notes"]
    return result


def test_manifest_actual_shape_preserves_string_ids_and_na():
    result = parse_runs_manifest(
        MANIFEST_HEADER + "\n"
        "ENS-00001-676,676,00001,temperate.deciduous,NA,NA,ensemble\n"
        "ENS-00002-676,676,00002,temperate.deciduous,NA,0.5,ensemble\n"
    )
    assert result == {
        "manifest_runs": [
            {"run_id": "ENS-00001-676", "site_id": "676", "ens_num": "00001",
             "pft_name": "temperate.deciduous", "trait": "NA", "quantile": "NA", "type": "ensemble"},
            {"run_id": "ENS-00002-676", "site_id": "676", "ens_num": "00002",
             "pft_name": "temperate.deciduous", "trait": "NA", "quantile": "0.5", "type": "ensemble"},
        ],
        "manifest_run_count": 2,
        "notes": [],
    }


def test_manifest_quoted_commas_escaped_quotes_multiline_crlf_and_bom():
    result = parse_runs_manifest(
        '\ufeff"run_id", "trait"\r\n'
        'ENS-00001-676,"leaf, stem and ""root""\r\nmeasurements"\r\n'
    )
    assert result["manifest_runs"] == [
        {"run_id": "ENS-00001-676", "trait": 'leaf, stem and "root"\r\nmeasurements'},
    ]
    assert result["manifest_run_count"] == 1
    assert result["notes"] == []


def test_manifest_header_whitespace_and_blank_rows():
    result = parse_runs_manifest(
        " \n\ufeff run_id , site_id \r\n\r\n  \r\n,\r\nENS-00001-676,676\r\n"
    )
    assert result["manifest_runs"] == [{"run_id": "ENS-00001-676", "site_id": "676"}]
    assert result["manifest_run_count"] == 1


def test_manifest_values_are_never_evaluated_or_coerced():
    result = parse_runs_manifest('run_id,trait\n=1+1,"@SUM(1,2)"\n00003,+42\n')
    assert result["manifest_runs"] == [
        {"run_id": "=1+1", "trait": "@SUM(1,2)"},
        {"run_id": "00003", "trait": "+42"},
    ]


@pytest.mark.parametrize("text", ["", " \t\r\n", "\ufeff", "run_id,site_id\n", "run_id\n\n \n"])
def test_manifest_empty_and_header_only_have_helpful_notes(text):
    result = assert_invalid_manifest(text)
    assert any(word in " ".join(result["notes"]).lower() for word in ("empty", "no run"))


@pytest.mark.parametrize("text", [
    "site_id,trait\n676,NA\n",
    "ENS-00001-676,676\n",
    "run_id,\nENS-00001-676,676\n",
    "run_id, \nENS-00001-676,676\n",
    "run_id,run_id\nENS-00001-676,676\n",
    "run_id, run_id \nENS-00001-676,676\n",
])
def test_manifest_rejects_missing_blank_and_duplicate_headers(text):
    assert_invalid_manifest(text)


@pytest.mark.parametrize("bad_row", [
    '"unclosed,marker',
    '"closed"marker,676',
    'unquoted"marker,676',
    'ENS-00002-676',
    'ENS-00002-676,676,extra_marker',
    ',676',
    '"  ",676',
])
def test_manifest_malformed_rows_discard_preceding_valid_rows_without_leaks(bad_row):
    result = assert_invalid_manifest("run_id,site_id\nENS-00001-676,676\n" + bad_row)
    assert "marker" not in str(result)
    assert "ENS-00001-676" not in str(result)


def test_manifest_oversized_field_is_graceful_and_does_not_change_global_limit(monkeypatch):
    field_limit = csv.field_size_limit()

    def unexpected_limit_change(*args):
        pytest.fail("Manifest parsing must not access the process-global CSV field limit")

    monkeypatch.setattr(csv, "field_size_limit", unexpected_limit_change)
    result = assert_invalid_manifest("run_id,trait\nvalid,NA\nnext," + "x" * (field_limit + 1))
    assert any("size" in note.lower() for note in result["notes"])


@pytest.mark.parametrize("payload", ["x" * MAX_MANIFEST_BYTES, "\u00e9" * (MAX_MANIFEST_BYTES // 2)])
def test_manifest_cap_counts_utf8_bytes(payload):
    result = assert_invalid_manifest("run_id\n" + payload)
    assert "1 MiB" in " ".join(result["notes"])


def test_manifest_exact_byte_cap_is_accepted_without_tail_sampling():
    prefix = "run_id,trait\n"
    row_count = 16
    row_bytes, extra = divmod(MAX_MANIFEST_BYTES - len(prefix), row_count)
    text = prefix + "".join(
        "x," + "v" * (row_bytes + (index < extra) - 3) + "\n"
        for index in range(row_count)
    )
    result = parse_runs_manifest(text)
    assert result["manifest_run_count"] == row_count
    assert len(result["manifest_runs"]) == row_count
    assert result["notes"] == []


def test_manifest_invalid_unicode_is_graceful():
    assert_invalid_manifest("run_id\n\ud800")


def test_config_full_summary_uses_only_allowlisted_fields():
    result = extract_config_summary(DECLARATION + """
        <pecan>
          <model><id> 0017 </id><type> SIPNET </type><name>secondary</name></model>
          <run>
            <site><id> 0676 </id><name> Example site </name></site>
            <start.date> 2004-01-01 </start.date>
            <end.date> 2005-12-31 </end.date>
          </run>
          <pfts>
            <pft><name> temperate.deciduous </name></pft>
            <pft><id>99</id></pft>
            <pft><name> temperate.coniferous </name></pft>
          </pfts>
          <ensemble><size> 0002 </size><variable> Vcmax </variable></ensemble>
          <host><name> example-worker </name></host>
        </pecan>
    """)
    assert result == {
        "config_summary": {
            "model_id": "0017", "model_type": "SIPNET", "site_id": "0676",
            "site_name": "Example site", "pfts": ["temperate.deciduous", "temperate.coniferous"],
            "ensemble_size": "0002", "ensemble_variable": "Vcmax",
            "start_date": "2004-01-01", "end_date": "2005-12-31",
            "host_name": "example-worker", "nc_varfile_mode": None,
        },
        "notes": [],
    }


def test_config_minimal_summary_has_all_fields_and_generic_declaration_warning():
    result = extract_config_summary("<pecan/>")
    assert result["config_summary"] == EMPTY_SUMMARY
    assert result["notes"]
    assert "XML declaration" in " ".join(result["notes"])


def test_config_singleton_pft_and_alternate_model_and_site_names():
    result = extract_config_summary(DECLARATION + """<pecan>
        <model><modeltype> SIPNET </modeltype></model>
        <run><site><sitename> Example site </sitename></site></run>
        <pfts><pft><name> temperate.deciduous </name></pft></pfts>
    </pecan>""")
    assert result["config_summary"] == {
        **EMPTY_SUMMARY, "model_type": "SIPNET", "site_name": "Example site", "pfts": ["temperate.deciduous"],
    }


@pytest.mark.parametrize("model", [
    "<model_type> SIPNET </model_type>",
    "<type/><modeltype> SIPNET </modeltype><name>ignored</name>",
    "<type><nested>not text</nested></type><modeltype> SIPNET </modeltype>",
])
def test_config_model_type_fallbacks_accept_only_text(model):
    result = extract_config_summary(DECLARATION + f"<pecan><model>{model}</model></pecan>")
    assert result["config_summary"]["model_type"] == "SIPNET"


@pytest.mark.parametrize("model", ["<id>17</id>", "<name>display name only</name>"])
def test_config_model_name_does_not_infer_a_model_type(model):
    result = extract_config_summary(DECLARATION + f"<pecan><model>{model}</model></pecan>")
    assert result["config_summary"]["model_type"] is None


def test_config_nested_dates_are_supported_without_direct_start_text_inference():
    result = extract_config_summary(DECLARATION + """<pecan><run>
        <start><date> 2004-01-01 </date></start>
        <end><date> 2005-12-31 </date></end>
    </run></pecan>""")
    assert result["config_summary"]["start_date"] == "2004-01-01"
    assert result["config_summary"]["end_date"] == "2005-12-31"


def test_config_empty_optional_tags_are_stripped_strings_and_missing_values_stay_none():
    result = extract_config_summary(DECLARATION + """<pecan>
        <ensemble><size/><variable> </variable></ensemble>
        <run><start><date/></start><end><date> \n </date></end></run>
        <host><name/></host><pfts/>
    </pecan>""")
    assert result["config_summary"] == {
        **EMPTY_SUMMARY, "ensemble_size": "", "ensemble_variable": "",
        "start_date": "", "end_date": "", "host_name": "",
    }
    assert result["notes"] == []


@pytest.mark.parametrize("element,value", [
    ("<nc_varfile_mode> legacy </nc_varfile_mode>", "legacy"),
    ("<nc_varfile_mode/>", ""),
    ("<run><inputs><nc_varfile_mode> </nc_varfile_mode></inputs></run>", ""),
])
def test_config_nc_varfile_presence_always_warns_even_when_empty(element, value):
    result = extract_config_summary(DECLARATION + f"<pecan>{element}</pecan>")
    assert result["config_summary"]["nc_varfile_mode"] == value
    assert any("workflow.R" in note and "variable reference bug" in note for note in result["notes"])


@pytest.mark.parametrize("xml", [
    "", " \n\ufeff", "<pecan><marker></pecan>", "<different/>",
    '<pecan attribute="marker"/>', '<pecan xmlns="marker"/>',
    "<pecan><model>marker<id>1</id></model></pecan>",
    '<!DOCTYPE pecan [<!ENTITY sample "marker">]><pecan><model><id>&sample;</id></model></pecan>',
    '<!DOCTYPE pecan SYSTEM "https://example.invalid/marker"><pecan/>',
    "<pecan><model><id>&undefined;</id></model></pecan>",
])
def test_config_malformed_or_unsafe_xml_is_graceful_and_sanitized(xml):
    result = extract_config_summary(xml)
    assert result["config_summary"] is None
    assert result["notes"]
    assert "marker" not in str(result)
    assert "https://" not in str(result)


def test_config_credentials_and_unrelated_fields_are_not_returned():
    result = extract_config_summary(DECLARATION + """<pecan>
        <model><id>17</id></model>
        <database><host>db_marker</host><user>user_marker</user><password>password_marker</password></database>
        <rabbitmq><url>amqp://example.invalid/queue_marker</url></rabbitmq>
        <host><name>example-worker</name><user>ssh_marker</user><password>host_marker</password></host>
        <unrelated>other_marker</unrelated>
    </pecan>""")
    assert result == {"config_summary": {**EMPTY_SUMMARY, "model_id": "17", "host_name": "example-worker"}, "notes": []}
    assert "marker" not in str(result)


@pytest.mark.parametrize("text", ["workflow.xml", "~/workflow.xml", "https://example.invalid/workflow.xml"])
def test_config_summary_never_reads_a_local_path_or_remote_url(text, monkeypatch):
    def unexpected_open(*args, **kwargs):
        pytest.fail("HTTP XML contents must never be treated as a local path")

    monkeypatch.setattr(Path, "open", unexpected_open)
    result = extract_config_summary(text)
    assert result["config_summary"] is None
    assert result["notes"]
    assert text not in str(result)


@pytest.mark.parametrize("payload", ["x" * MAX_CONFIG_BYTES, "\u00e9" * (MAX_CONFIG_BYTES // 2)])
def test_config_summary_cap_counts_utf8_bytes(payload):
    result = extract_config_summary("<pecan><unused>" + payload + "</unused></pecan>")
    assert result["config_summary"] is None
    assert "1 MiB" in " ".join(result["notes"])


def test_config_summary_accepts_exact_byte_cap():
    prefix, suffix = "<pecan><unused>", "</unused></pecan>"
    text = prefix + "x" * (MAX_CONFIG_BYTES - len(prefix) - len(suffix)) + suffix
    assert extract_config_summary(text)["config_summary"] == EMPTY_SUMMARY


def test_config_summary_invalid_unicode_is_graceful():
    result = extract_config_summary("<pecan><unused>\ud800</unused></pecan>")
    assert result["config_summary"] is None
    assert result["notes"]
