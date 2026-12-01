"""Small HubSpot API wrapper with retries and readable errors."""
import time

import requests

BASE_URL = "https://api.hubapi.com"


class HubSpotError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HubSpot {status}: {body[:300]}")
        self.status = status
        self.body = body


class HubSpot:
    def __init__(self, token):
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        })

    def request(self, method, path, json=None, params=None, retries=3):
        """Call the API, retrying on rate limits (429) and server errors (5xx)."""
        for attempt in range(retries + 1):
            resp = self.session.request(method, BASE_URL + path, json=json, params=params, timeout=30)
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt < retries:
                    time.sleep(2 ** attempt)
                    continue
            if not resp.ok:
                raise HubSpotError(resp.status_code, resp.text)
            return resp.json() if resp.content else {}

    # --- Companies ---
    def find_company_by(self, prop, value):
        body = {
            "filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}],
            "properties": ["name", "stripe_customer_id"],
            "limit": 1,
        }
        results = self.request("POST", "/crm/v3/objects/companies/search", json=body)["results"]
        return results[0] if results else None

    def create_company(self, properties):
        return self.request("POST", "/crm/v3/objects/companies", json={"properties": properties})

    def update_company(self, company_id, properties):
        return self.request("PATCH", f"/crm/v3/objects/companies/{company_id}", json={"properties": properties})

    def get_company(self, company_id, properties):
        return self.request("GET", f"/crm/v3/objects/companies/{company_id}",
                            params={"properties": ",".join(properties)})

    # --- Deals ---
    def find_deal_by_name(self, name):
        body = {
            "filterGroups": [{"filters": [{"propertyName": "dealname", "operator": "EQ", "value": name}]}],
            "properties": ["dealname", "dealstage", "amount"],
            "limit": 1,
        }
        results = self.request("POST", "/crm/v3/objects/deals/search", json=body)["results"]
        return results[0] if results else None

    def create_deal(self, properties):
        return self.request("POST", "/crm/v3/objects/deals", json={"properties": properties})

    def update_deal(self, deal_id, properties):
        return self.request("PATCH", f"/crm/v3/objects/deals/{deal_id}", json={"properties": properties})

    def associate_deal_to_company(self, deal_id, company_id):
        return self.request("PUT", f"/crm/v4/objects/deals/{deal_id}/associations/default/companies/{company_id}")

    # --- Tasks ---
    def company_tasks(self, company_id, properties):
        """All tasks associated with a company, with the requested properties."""
        ids, after = [], None
        while True:
            params = {"limit": 500, **({"after": after} if after else {})}
            page = self.request("GET", f"/crm/v4/objects/companies/{company_id}/associations/tasks", params=params)
            ids += [str(r["toObjectId"]) for r in page.get("results", [])]
            after = page.get("paging", {}).get("next", {}).get("after")
            if not after:
                break
        tasks = []
        for i in range(0, len(ids), 100):
            batch = self.request("POST", "/crm/v3/objects/tasks/batch/read", json={
                "properties": properties, "inputs": [{"id": t} for t in ids[i:i + 100]]})
            tasks += batch["results"]
        return tasks

    def update_task(self, task_id, properties):
        return self.request("PATCH", f"/crm/v3/objects/tasks/{task_id}", json={"properties": properties})

    # --- Properties ---
    def create_property_group(self, object_type, name, label):
        try:
            return self.request("POST", f"/crm/v3/properties/{object_type}/groups",
                                json={"name": name, "label": label})
        except HubSpotError as e:
            if e.status == 409:  # already exists
                return None
            raise

    def create_property(self, object_type, definition):
        try:
            return self.request("POST", f"/crm/v3/properties/{object_type}", json=definition)
        except HubSpotError as e:
            if e.status == 409:  # already exists
                return None
            raise

    def update_property(self, object_type, name, changes):
        return self.request("PATCH", f"/crm/v3/properties/{object_type}/{name}", json=changes)
