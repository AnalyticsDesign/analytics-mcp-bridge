"""公開allowlistと入出力契約。schema参照はローカルだけで展開する。"""
from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4
from urllib.parse import urldefrag

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

ROOT = Path(__file__).resolve().parents[2]
MAX_RESULT_BYTES = 2 * 1024 * 1024
RETRYABLE = {'UPSTREAM_UNAVAILABLE','DEADLINE_EXCEEDED','STORE_UNAVAILABLE','AUDIT_UNAVAILABLE','RATE_LIMITED','UPSTREAM_QUOTA_EXCEEDED'}

class ToolInputError(Exception): pass
class ToolFailure(Exception):
    def __init__(self, code, *, details=(), retry_after=None):
        self.code, self.details, self.retry_after = code, list(details), retry_after
        super().__init__(code)

class FixedContracts:
    def __init__(self, root=ROOT):
        self.manifest = json.loads((Path(root) / 'schemas/fixed-mcp-tools.json').read_text())['tools']
        self.inputs = {t['name']: Draft202012Validator(t['inputSchema']) for t in self.manifest}
        self.outputs = {t['name']: Draft202012Validator(t['outputSchema']) for t in self.manifest}

    def tools(self):
        return deepcopy(self.manifest)

    def validate_input(self, name, arguments):
        if name not in self.inputs or not self.inputs[name].is_valid(arguments):
            raise ToolInputError('Invalid tool arguments')

    def failure(self, name, failure, *, request_id):
        return {'status': 'error', 'error': {'code': failure.code}, 'request_id': request_id}


class ToolContracts:
    def __init__(self, root=ROOT, *, bigquery=False):
        documents = [json.loads((Path(root)/'schemas'/name).read_text()) for name in ['mcp-results.schema.json','definition.schema.json']]
        registry = {doc['$id']: doc for doc in documents}
        def expand(node, document=None, active=()):
            if isinstance(node,list): return [expand(value,document,active) for value in node]
            if not isinstance(node,dict): return node
            if '$ref' in node:
                uri, fragment = urldefrag(node['$ref'])
                target = registry.get(uri) if uri else document
                if target is None: raise ValueError('Unknown local schema reference')
                key = (target['$id'],fragment)
                if key in active: raise ValueError('Cyclic schema reference')
                pointed = target
                if fragment:
                    if not fragment.startswith('/'): raise ValueError('Unsupported schema anchor')
                    for part in fragment[1:].split('/'):
                        pointed = pointed[part.replace('~1','/').replace('~0','~')]
                merged = {**pointed, **{key:value for key,value in node.items() if key!='$ref'}}
                return expand(merged,target,(*active,key))
            return {key:expand(value,document,active) for key,value in node.items() if key!='$id'}
        self.manifest = {}
        for tool in json.loads((Path(root)/'schemas/mcp-tools.json').read_text())['tools']:
            tool = deepcopy(tool); tool['outputSchema'] = expand(tool['outputSchema'])
            Draft202012Validator.check_schema(tool['outputSchema'])
            self.manifest[tool['name']] = tool
        if bigquery:
            for tool in json.loads((Path(root)/"schemas/bigquery-tools.json").read_text())["tools"]:
                # Keep the common versioned success/error envelopes.
                output = deepcopy(self.manifest["bridge_list_resources"]["outputSchema"])
                output["oneOf"][0]["properties"]["data"] = tool.pop("resultData")
                tool["outputSchema"] = output
                self.manifest[tool["name"]] = tool
        self.inputs = {name:Draft202012Validator(tool['inputSchema'],format_checker=FormatChecker()) for name,tool in self.manifest.items()}
        self.outputs = {name:Draft202012Validator(tool['outputSchema'],format_checker=FormatChecker()) for name,tool in self.manifest.items()}

    def tools(self): return deepcopy(list(self.manifest.values()))

    def validate_input(self, name, arguments):
        try: self.inputs[name].validate(arguments)
        except (KeyError,ValidationError): raise ToolInputError('Invalid tool arguments') from None

    def validate_output(self, name, result): self.outputs[name].validate(result)

    def failure(self, name, failure, *, request_id=None):
        error={'code':failure.code,'message':'Operation could not be completed.','retryable':failure.code in RETRYABLE}
        if failure.details: error['details']=failure.details[:20]
        if failure.retry_after is not None: error['retry_after_seconds']=failure.retry_after
        result={'contract_version':'1.0','request_id':request_id or str(uuid4()),'status':'error','error':error,'warnings':[]}
        self.validate_output(name,result)
        return result

    def success(self, name, data, *, status='ok', warnings=(), request_id=None):
        result={'contract_version':'1.0','request_id':request_id or str(uuid4()),'status':status,'data':data,'warnings':list(warnings)}
        self.validate_output(name,result)
        if len(json.dumps(result,ensure_ascii=False,separators=(',',':')).encode()) > MAX_RESULT_BYTES:
            return self.failure(name,ToolFailure('RESULT_TOO_LARGE'),request_id=result['request_id'])
        return result
