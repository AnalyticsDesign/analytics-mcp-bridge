from oauth_support import MemoryDocs
from tool_contracts import ToolFailure
import pytest


def test_shared_resource_detach_leaves_other_company_and_publication_intact():
    from company_resources import CompanyResources
    docs = MemoryDocs()
    view = "example-project.public.shared"
    docs.atomic(lambda tx: tx.put("connections", "sales", {"kind":"bigquery","enabled":True,
                      "acl_state":"verified","published_views":[view]}))
    docs.atomic(lambda tx: tx.put("resources", "123", {"published":True,"display_name":"Unclassified"}))
    resource = {"connection_id":"sales","kind":"bigquery_view","external_id":view}
    for company in ("x","y"):
        docs.atomic(lambda tx: CompanyResources.save(tx,company,company.upper(),0))
        docs.atomic(lambda tx: CompanyResources.link(tx,company,resource,True,1))
    docs.atomic(lambda tx:CompanyResources.link(tx,"x",resource,False,2))
    assert docs.atomic(lambda tx:CompanyResources.search(tx,"x")) == []
    assert docs.atomic(lambda tx:CompanyResources.search(tx,"y")) == [resource]
    assert len(docs.atomic(lambda tx:CompanyResources.search(tx,None))) == 2
    assert docs.atomic(lambda tx:CompanyResources.search(tx,None,unclassified=True))[0]["external_id"] == "properties/123"
    row = docs.atomic(lambda tx: tx.get("connections","sales"))
    docs.atomic(lambda tx: tx.put("connections","sales",{**row,"enabled":False}))
    assert docs.atomic(lambda tx:CompanyResources.search(tx,"y")) == []
    with pytest.raises(ToolFailure):
        docs.atomic(lambda tx:CompanyResources.link(tx,"x",resource,True,3))
