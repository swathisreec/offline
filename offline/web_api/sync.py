import frappe
import requests
import json

CLOUD_URL  = "https://big16.anther.tech"
API_KEY    = "b93e4ce861c661b"
API_SECRET = "dbe7177b2742037"
BRANCH_ID  = "BRANCH-A"

def get_headers():
    return {
        "Authorization": f"token {API_KEY}:{API_SECRET}",
        "Content-Type":  "application/json"
    }

def is_internet_available():
    try:
        requests.get("https://8.8.8.8", timeout=3)
        return True
    except Exception:
        return False

def run_sync():
    if not is_internet_available():
        return
    execute_push()
    execute_pull()

def mark_not_synced(doc, method):
    frappe.db.set_value("Sales Invoice", doc.name, {
        "custom_sync_status": "Not Synced",
        "custom_branch_id":   BRANCH_ID
    })
    frappe.db.commit()



def execute_push():
    """Pushes local submitted invoices to Cloud with reliability checks"""
    pending = frappe.get_all(
        "Sales Invoice",
        filters={
            "custom_sync_status": "Not Synced",
            "docstatus": 1
        },
        fields=["name"]
    )

    if not pending:
        return

    for entry in pending:
        doc = frappe.get_doc("Sales Invoice", entry.name)
        payload = doc.as_dict()

        # 1. Clean child tables (remove local IDs)
        for table in ["items", "taxes", "payments", "payment_schedule", "item_wise_tax_details"]:
            for row in payload.get(table) or []:
                for key in ["name", "parent", "parenttype", "parentfield", "serial_and_batch_bundle"]:
                    row.pop(key, None)

        # 2. Clean parent metadata
        for key in ["name", "owner", "creation", "modified", "modified_by", 
                    "pos_profile", "amended_from", "idx", "__onload", "__last_sync_on"]:
            payload.pop(key, None)

        payload["custom_branch_id"]   = BRANCH_ID
        payload["custom_sync_status"] = "Synced"
        payload["docstatus"]          = 1  # Force Cloud to Submit immediately

        try:
            # Increase timeout to 30s to prevent 'stuck' status on slow networks
            res = requests.post(
                f"{CLOUD_URL}/api/resource/Sales Invoice",
                data=frappe.as_json(payload),
                headers=get_headers(),
                timeout=30 
            )

            # Success: Invoice created and submitted on cloud
            if res.status_code == 200:
                cloud_name = res.json().get("data", {}).get("name")
                frappe.db.set_value("Sales Invoice", doc.name, {
                    "custom_sync_status": "Synced",
                    "custom_cloud_doc_name": cloud_name
                }, update_modified=False)
                frappe.db.commit()
                print(f"Sync Success: {doc.name}")

            # Duplicate Handling: If it's already on cloud, update local status to Synced
            elif res.status_code == 409 or "already exists" in res.text.lower():
                frappe.db.set_value("Sales Invoice", doc.name, "custom_sync_status", "Synced")
                frappe.db.commit()
                print(f"Recovery: {doc.name} was already on cloud. Updated status locally.")

            else:
                # Log any other error (validation, missing accounts, etc.)
                frappe.log_error(f"Push Failed: {doc.name}", res.text)

        except requests.exceptions.Timeout:
            frappe.log_error("Push Timeout", f"Cloud took too long for {doc.name}")
        except Exception as e:
            frappe.log_error("Push Exception", str(e))
# ─────────────────────────────────────────
# PULL — invoices from other branches on cloud → local
# only pulls what is NOT from this branch and NOT already here
# ─────────────────────────────────────────
def execute_pull():
    """Fetches new submitted invoices from other branches on Cloud to Local"""
    # Get the latest modified date from local synced records
    result = frappe.db.sql("""
        SELECT MAX(modified)
        FROM `tabSales Invoice`
        WHERE custom_sync_status = 'Synced'
    """)
    last_modified = str(result[0][0]) if result[0][0] else "2026-01-01 00:00:00"

    try:
        # Step 1 — Get list of invoices from cloud
        list_res = requests.get(
            f"{CLOUD_URL}/api/resource/Sales Invoice",
            params={
                "filters": json.dumps([
                    ["modified",         ">",  last_modified],
                    ["docstatus",        "=",  1],
                    ["custom_branch_id", "!=", BRANCH_ID]
                ]),
                "fields": json.dumps(["name", "modified"]),
                "limit_page_length": 50,
                "order_by": "modified asc"
            },
            headers=get_headers(),
            timeout=20
        )

        if list_res.status_code != 200:
            frappe.log_error("PULL List Error", list_res.text)
            return

        cloud_invoices = list_res.json().get("data", [])

        for inv_stub in cloud_invoices:
            inv_name = inv_stub["name"]

            # Skip if already exists locally
            if frappe.db.exists("Sales Invoice", {"custom_cloud_doc_name": inv_name}):
                continue

            # Step 2 — Fetch full invoice details
            detail_res = requests.get(
                f"{CLOUD_URL}/api/resource/Sales Invoice/{inv_name}",
                headers=get_headers(),
                timeout=15
            )

            if detail_res.status_code == 200:
                full_data = detail_res.json().get("data", {})

                # Scrub metadata
                for key in ["name", "owner", "creation", "modified", "modified_by", "idx", "amended_from"]:
                    full_data.pop(key, None)

                for table in ["items", "taxes", "payments", "payment_schedule"]:
                    for row in full_data.get(table) or []:
                       
                        for key in ["name", "parent", "parenttype", "parentfield", "docstatus", "serial_and_batch_bundle"]:
                            row.pop(key, None)

                full_data["custom_sync_status"]    = "Synced"
                full_data["custom_cloud_doc_name"] = inv_name
                full_data["docstatus"]             = 1 

                try:
                    new_doc = frappe.get_doc(full_data)
                    
                    new_doc.flags.ignore_permissions = True
                    new_doc.flags.ignore_links = True  
                    new_doc.flags.ignore_validate = True 
                    
                    new_doc.insert()
                    frappe.db.commit()
                    print(f"Pull Success: {inv_name} downloaded.")

                except Exception as e:
                    frappe.log_error(f"PULL Insert Failed: {inv_name}", frappe.get_traceback())
                    frappe.db.rollback()

    except Exception as e:
        frappe.log_error("PULL Global Exception", str(e))