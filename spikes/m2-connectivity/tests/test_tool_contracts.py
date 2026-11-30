from copy import deepcopy
import json
from pathlib import Path
import pytest
from tool_contracts import ToolContracts, ToolInputError, ToolFailure

ROOT = Path(__file__).resolve().parents[3]

def test_published_tool_outputs_expand_only_local_refs_and_validate_examples():
    contracts = ToolContracts()
    tools = contracts.tools()
    assert len(tools) == 8
    examples = json.loads((ROOT / 'config/examples/mcp-exchanges.json').read_text())
    for tool in tools:
        assert 'urn:' not in json.dumps(tool['outputSchema'])
        contracts.validate_output(tool['name'], examples[tool['name']]['output'])
        assert tool['annotations']['readOnlyHint'] is True
        assert tool['annotations']['destructiveHint'] is False

@pytest.mark.parametrize('args', [{'property_id': '0123'}, {'property_id': 123}, {'property_id': '123', 'access_token': 'never-forward'}])
def test_noncanonical_property_or_credentials_are_rejected_before_execution(args):
    with pytest.raises(ToolInputError): ToolContracts().validate_input('ga4_get_property', args)

def test_unknown_schema_refs_fail_locally_without_fetch(tmp_path):
    target=tmp_path/'schemas'; target.mkdir()
    for name in ['mcp-tools.json','mcp-results.schema.json','definition.schema.json']:
        (target/name).write_text((ROOT/'schemas'/name).read_text())
    manifest=json.loads((target/'mcp-tools.json').read_text())
    manifest['tools'][0]['outputSchema']={'$ref':'https://untrusted.example/schema'}
    (target/'mcp-tools.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError): ToolContracts(tmp_path)

def test_response_over_2mib_is_error_instead_of_silent_truncation():
    contracts=ToolContracts()
    result=contracts.success('ga4_get_property', {'property_id':'123','property':{'large':'あ'*800000}})
    assert result['status']=='error' and result['error']['code']=='RESULT_TOO_LARGE'
    assert 'data' not in result

def test_argument_errors_have_fixed_details_and_never_leak_values():
    payload=ToolContracts().failure('ga4_run_report', ToolFailure('INVALID_ARGUMENT', details=[{'json_pointer':'/date_ranges','message':'Check the date order.'}]))
    assert payload['error']['retryable'] is False
    assert payload['error']['details'][0]['json_pointer']=='/date_ranges'
