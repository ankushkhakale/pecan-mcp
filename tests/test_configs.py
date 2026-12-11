"""Bounded and sanitized XML-to-configuration conversion contracts."""

import io
from pathlib import Path

import pytest

from pecan_mcp import configs
from pecan_mcp.configs import MAX_CONFIG_BYTES, parse_config_input

DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>'


def test_dictionary_is_returned_unchanged_without_xml_warnings():
    config = {"model": {"id": 1}, "pfts": ["original"], "nc_varfile_mode": None}
    normalized, warnings = parse_config_input(config)
    assert normalized is config
    assert normalized["model"] is config["model"]
    assert warnings == []


def test_nested_configuration_matches_existing_json_validator_shape():
    normalized, warnings = parse_config_input(DECLARATION + """
        <pecan>
          <model><id> 17 </id></model>
          <run>
            <site><id> 22 </id></site>
            <inputs><met><id> 38 </id></met></inputs>
          </run>
          <pfts><pft><name> temperate.deciduous </name></pft></pfts>
        </pecan>
    """)
    assert normalized == {
        "model": {"id": "17"},
        "run": {"site": {"id": "22"}, "inputs": {"met": {"id": "38"}}},
        "pfts": {"pft": {"name": "temperate.deciduous"}},
    }
    assert warnings == []


def test_repeated_siblings_become_lists_in_original_order():
    normalized, _ = parse_config_input("""<pecan>
        <pfts>
          <pft><name>first</name></pft>
          <pft><id>2</id></pft>
          <pft><name>third</name></pft>
        </pfts>
        <option> one </option><other>middle</other><option>two</option><option>three</option>
    </pecan>""")
    assert normalized == {
        "pfts": {"pft": [{"name": "first"}, {"id": "2"}, {"name": "third"}]},
        "option": ["one", "two", "three"],
        "other": "middle",
    }


def test_empty_leaves_and_nested_nc_varfile_mode_are_not_dropped():
    normalized, warnings = parse_config_input("""<pecan>
        <nc_varfile_mode/>
        <run><inputs><nc_varfile_mode> </nc_varfile_mode></inputs></run>
        <empty></empty><blank> \n\t </blank>
    </pecan>""")
    assert normalized == {
        "nc_varfile_mode": "",
        "run": {"inputs": {"nc_varfile_mode": ""}},
        "empty": "",
        "blank": "",
    }
    assert all(warning["field"] != "nc_varfile_mode" for warning in warnings)


def test_missing_declaration_has_structured_pecan_quirk_warning():
    normalized, warnings = parse_config_input("<pecan/>")
    assert normalized == {}
    assert len(warnings) == 1
    assert warnings[0]["field"] == "xml_declaration"
    assert "PEcAn API" in warnings[0]["message"]
    assert "quirk" in warnings[0]["message"]


@pytest.mark.parametrize("prefix", ["", " \n\t", "\ufeff", "\ufeff \n", " \n\ufeff\t"])
def test_raw_xml_accepts_bom_and_leading_whitespace(prefix):
    assert parse_config_input(prefix + DECLARATION + "<pecan><id>1</id></pecan>") == (
        {"id": "1"}, [],
    )


@pytest.mark.parametrize("declaration", [
    '<?xml version="1.0"?>',
    "<?xml version='1.0' encoding='utf-8'?>",
    '<?xml version="1.0" encoding="UTF8"?>',
])
def test_optional_encoding_in_valid_xml_declaration(declaration):
    assert parse_config_input(declaration + "<pecan/>") == ({}, [])


def test_predefined_entities_and_cdata_remain_literal_text():
    normalized, _ = parse_config_input(
        "<pecan><name> A &amp; B &lt; C </name><value><![CDATA[ <literal> ]]></value></pecan>"
    )
    assert normalized == {"name": "A & B < C", "value": "<literal>"}


def test_comments_and_processing_instructions_are_not_configuration_keys():
    normalized, _ = parse_config_input(
        "<pecan><!-- note --><?local ignored?><model><id>1</id></model></pecan>"
    )
    assert normalized == {"model": {"id": "1"}}


@pytest.mark.parametrize("suffix", [".xml", ".XML", ".XmL"])
def test_utf8_file_paths_are_case_insensitive_and_accept_bom(tmp_path, suffix):
    path = tmp_path / ("workflow" + suffix)
    path.write_bytes(("\ufeff \n" + DECLARATION + "<pecan><name>caf\u00e9</name></pecan>").encode("utf-8"))
    assert parse_config_input(str(path)) == ({"name": "caf\u00e9"}, [])


def test_xml_file_without_declaration_warns(tmp_path):
    path = tmp_path / "workflow.xml"
    path.write_text("<pecan/>", encoding="utf-8")
    assert parse_config_input(str(path))[1][0]["field"] == "xml_declaration"


def test_xml_paths_expand_user_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / "workflow.xml").write_text(DECLARATION + "<pecan/>", encoding="utf-8")
    assert parse_config_input("~/workflow.xml") == ({}, [])


@pytest.mark.parametrize("value", [None, True, 42, 1.5, [], b"<pecan/>", Path("workflow.xml")])
def test_non_dictionary_non_string_inputs_raise_sanitized_value_error(value):
    with pytest.raises(ValueError, match="Configuration must be"):
        parse_config_input(value)


@pytest.mark.parametrize("value", ["", " \n\t", '{"model": {"id": 1}}', "[]", "null", "workflow.json"])
def test_strings_are_xml_or_xml_paths_not_json_text(value):
    with pytest.raises(ValueError, match="Expected raw XML"):
        parse_config_input(value)


def test_remote_url_is_not_fetched():
    with pytest.raises(ValueError, match="server-local"):
        parse_config_input("https://example.invalid/workflow.xml")


@pytest.mark.parametrize("xml", [
    "<pecan><secret_marker></pecan>",
    "<pecan><value>&unknown;</value></pecan>",
    "<pecan/><pecan/>",
    "<pecan>\x00</pecan>",
    "<", "<?xml", "<!-- secret_marker -->",
])
def test_parse_errors_do_not_expose_xml(xml):
    with pytest.raises(ValueError) as error:
        parse_config_input(xml)
    assert str(error.value) == "Malformed XML configuration."
    assert "secret_marker" not in str(error.value)


@pytest.mark.parametrize("xml", ["<workflow/>", "<Pecan/>", "<configuration><pecan/></configuration>"])
def test_root_must_be_pecan(xml):
    with pytest.raises(ValueError, match="pecan root"):
        parse_config_input(xml)


@pytest.mark.parametrize("xml", [
    '<!DOCTYPE pecan><pecan/>',
    '<!DOCTYPE pecan [<!ENTITY secret "secret_marker">]><pecan>&secret;</pecan>',
    '<!DOCTYPE pecan SYSTEM "https://example.invalid/schema.dtd"><pecan/>',
    '<!DOCTYPE pecan PUBLIC "identifier" "https://example.invalid/schema.dtd"><pecan/>',
    '<!ENTITY secret SYSTEM "https://example.invalid/secret"><pecan/>',
    '<!doctype pecan><pecan/>',
    '<!DOCTYPE pecan [<!ENTITY % external SYSTEM "https://example.invalid/entity">%external;]><pecan/>',
])
def test_dtd_and_entity_declarations_are_rejected_before_parsing(xml, monkeypatch):
    def unexpected_parse(*args, **kwargs):
        pytest.fail("Unsafe declarations must be rejected before XML parsing")

    monkeypatch.setattr(configs.ET, "iterparse", unexpected_parse)
    with pytest.raises(ValueError, match="DTD and entity declarations") as error:
        parse_config_input(xml)
    assert "secret_marker" not in str(error.value)
    assert "https://" not in str(error.value)


def test_external_file_entity_is_never_resolved(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("secret_marker", encoding="utf-8")
    xml = f'<!DOCTYPE pecan [<!ENTITY secret SYSTEM "{secret.as_uri()}">]><pecan>&secret;</pecan>'
    with pytest.raises(ValueError, match="DTD and entity declarations") as error:
        parse_config_input(xml)
    assert str(secret) not in str(error.value)
    assert "secret_marker" not in str(error.value)


@pytest.mark.parametrize("xml", [
    '<pecan xmlns="urn:pecan"><model/></pecan>',
    '<p:pecan xmlns:p="urn:pecan"/>',
    '<pecan xmlns:p="urn:unused"/>',
    '<pecan xmlns=""/>',
    '<pecan><model xmlns="urn:model"/></pecan>',
    '<pecan xmlns:xi="http://www.w3.org/2001/XInclude"><xi:include href="https://example.invalid/input.xml"/></pecan>',
])
def test_namespaces_and_xinclude_are_rejected(xml):
    with pytest.raises(ValueError, match="namespaces are not supported"):
        parse_config_input(xml)


@pytest.mark.parametrize("xml", [
    '<pecan secret="secret_marker"/>',
    '<pecan><model id="secret_marker"/></pecan>',
])
def test_attributes_are_rejected_instead_of_silently_lost(xml):
    with pytest.raises(ValueError, match="attributes are not supported") as error:
        parse_config_input(xml)
    assert "secret_marker" not in str(error.value)


@pytest.mark.parametrize("xml", [
    '<pecan>secret_marker<model/></pecan>',
    '<pecan><model/>secret_marker</pecan>',
    '<pecan><model>secret_marker<id>1</id></model></pecan>',
])
def test_mixed_content_is_rejected_instead_of_silently_lost(xml):
    with pytest.raises(ValueError, match="Mixed XML") as error:
        parse_config_input(xml)
    assert "secret_marker" not in str(error.value)


def test_text_only_root_is_not_a_configuration_mapping():
    with pytest.raises(ValueError, match="must contain configuration elements"):
        parse_config_input("<pecan>secret_marker</pecan>")


@pytest.mark.parametrize("kind", ["missing", "directory", "null"])
def test_invalid_local_paths_have_no_path_in_error(tmp_path, kind):
    path = tmp_path / "private_workflow.xml"
    if kind == "directory":
        path.mkdir()
    value = str(path) + ("\x00" if kind == "null" else "")
    with pytest.raises(ValueError) as error:
        parse_config_input(value)
    assert str(tmp_path) not in str(error.value)
    assert path.name not in str(error.value)


def test_os_errors_are_sanitized(tmp_path, monkeypatch):
    path = tmp_path / "private_workflow.xml"

    def denied(*args, **kwargs):
        raise PermissionError(f"secret_marker: {path}")

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(ValueError, match="Unable to read") as error:
        parse_config_input(str(path))
    assert str(path) not in str(error.value)
    assert "secret_marker" not in str(error.value)


def test_missing_home_expansion_is_sanitized(monkeypatch):
    def unavailable_home(*args, **kwargs):
        raise RuntimeError("secret_marker")

    monkeypatch.setattr(Path, "expanduser", unavailable_home)
    with pytest.raises(ValueError, match="Unable to read") as error:
        parse_config_input("~/workflow.xml")
    assert "secret_marker" not in str(error.value)


@pytest.mark.parametrize("content", [b"\xff", b"\xfe\xff\x00<\x00p", b"<pecan>caf\xe9</pecan>"])
def test_non_utf8_files_are_rejected_without_disclosing_path(tmp_path, content):
    path = tmp_path / "private_workflow.xml"
    path.write_bytes(content)
    with pytest.raises(ValueError, match="UTF-8") as error:
        parse_config_input(str(path))
    assert str(path) not in str(error.value)


def test_non_utf8_xml_encoding_declaration_is_rejected():
    with pytest.raises(ValueError, match="UTF-8"):
        parse_config_input('<?xml version="1.0" encoding="ISO-8859-1"?><pecan/>')


def test_lone_surrogate_is_a_sanitized_value_error():
    with pytest.raises(ValueError, match="UTF-8"):
        parse_config_input("<pecan>\ud800</pecan>")


@pytest.mark.parametrize("fill", ["a", "\u00e9"])
def test_raw_xml_byte_cap_is_checked_before_parsing(fill, monkeypatch):
    def unexpected_parse(*args, **kwargs):
        pytest.fail("Oversized XML must be rejected before parsing")

    monkeypatch.setattr(configs.ET, "iterparse", unexpected_parse)
    with pytest.raises(ValueError, match="1 MiB"):
        parse_config_input("<pecan>" + fill * (MAX_CONFIG_BYTES // len(fill.encode("utf-8"))) + "</pecan>")


def test_raw_xml_exactly_at_byte_cap_is_accepted():
    wrapper = "<pecan><value></value></pecan>"
    value = "a" * (MAX_CONFIG_BYTES - len(wrapper))
    normalized, _ = parse_config_input("<pecan><value>" + value + "</value></pecan>")
    assert normalized == {"value": value}


def test_file_exactly_at_byte_cap_is_accepted(tmp_path):
    path = tmp_path / "workflow.xml"
    wrapper = "<pecan><value></value></pecan>"
    value = "a" * (MAX_CONFIG_BYTES - len(wrapper))
    path.write_bytes(("<pecan><value>" + value + "</value></pecan>").encode("utf-8"))
    assert parse_config_input(str(path))[0] == {"value": value}


def test_file_over_byte_cap_is_rejected(tmp_path):
    path = tmp_path / "workflow.xml"
    path.write_bytes(b"a" * (MAX_CONFIG_BYTES + 1))
    with pytest.raises(ValueError, match="1 MiB"):
        parse_config_input(str(path))


def test_file_reads_only_one_bounded_chunk(tmp_path, monkeypatch):
    reads = []

    class BoundedSource(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    source = BoundedSource(b"a" * (MAX_CONFIG_BYTES + 10))
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: source)
    with pytest.raises(ValueError, match="1 MiB"):
        parse_config_input(str(tmp_path / "workflow.xml"))
    assert reads == [MAX_CONFIG_BYTES + 1]


def test_deeply_nested_xml_does_not_raise_recursion_error():
    depth = 1_500
    xml = "<pecan>" + "<nested>" * depth + "value" + "</nested>" * depth + "</pecan>"
    normalized, _ = parse_config_input(xml)
    for _ in range(depth - 1):
        normalized = normalized["nested"]
    assert normalized == {"nested": "value"}
