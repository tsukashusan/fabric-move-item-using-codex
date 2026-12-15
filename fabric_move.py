"""Move Fabric item definitions between workspaces using the Fabric REST API."""

import argparse
import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
from tempfile import NamedTemporaryFile
from textwrap import indent
import time
from typing import TextIO
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


API_ROOT = "https://api.fabric.microsoft.com"
DEFAULT_LOG_DIR = Path(__file__).resolve().with_name("logs")


class FabricError(Exception):
    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_after(headers, default):
    return max(1, int(headers.get("Retry-After", default)))


def format_trace_body(body):
    if not body:
        return "(empty)"
    text = body.decode("utf-8", errors="replace")
    try:
        return json.dumps(json.loads(text), indent=2, ensure_ascii=False)
    except (ValueError, RecursionError):
        return text


@dataclass
class FabricClient:
    operation_timeout: int
    trace_file: TextIO | None = field(default=None, repr=False)
    token: str = field(default="", init=False, repr=False)
    expires_at: int = field(default=0, init=False)
    opener: object = field(default_factory=lambda: build_opener(NoRedirect()), init=False)
    request_number: int = field(default=0, init=False)

    def access_token(self):
        if time.time() + 60 >= self.expires_at:
            result = subprocess.run(
                ["az", "account", "get-access-token", "--resource", API_ROOT,
                 "--output", "json", "--only-show-errors"],
                capture_output=True, text=True, timeout=60, check=False,
            )
            if result.returncode:
                raise FabricError(f"Azure CLI authentication failed. {result.stderr.strip()}")
            credentials = json.loads(result.stdout)
            self.token = credentials["accessToken"]
            self.expires_at = int(credentials["expires_on"])
        return self.token

    def write_trace(self, title, lines, *, body=None):
        if self.trace_file is None:
            return
        timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        heading = f"--- {title} #{self.request_number} | {timestamp} ---"
        self.trace_file.write("\n".join([heading, *lines]) + "\n")
        if body is not None:
            self.trace_file.write(indent(format_trace_body(body), "  ") + "\n")
        self.trace_file.write("\n")
        self.trace_file.flush()

    def request(self, method, endpoint, body=None, *, deadline=None):
        url = f"{API_ROOT}/v1{endpoint}" if endpoint.startswith("/") else endpoint
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc) != ("https", "api.fabric.microsoft.com"):
            raise FabricError(f"Unexpected Fabric API URL: {url}")
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode() if body is not None else None
        for attempt in range(5):
            request = Request(url, data=data, method=method, headers={
                "Authorization": f"Bearer {self.access_token()}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            })
            timeout = 120
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    raise FabricError("Fabric operation exceeded its timeout.")
            self.request_number += 1
            query = parse_qsl(parsed.query, keep_blank_values=True)
            self.write_trace("Request", [
                f"{method} {url}",
                f"Attempt: {attempt + 1}",
                "Query parameters:",
                *([f"  {key!r} = {value!r}" for key, value in query] or ["  (none)"]),
                "Request body:",
            ], body=data or b"")
            try:
                try:
                    response = self.opener.open(request, timeout=timeout)
                except HTTPError as error:
                    response = error
                with response:
                    raw = response.read()
            except (OSError, HTTPException) as error:
                self.write_trace("Transport error", [str(error)])
                raise FabricError(f"{method} {url} failed: {error}") from error
            status, headers = response.status, response.headers
            self.write_trace("Response", [
                f"HTTP status: {status}",
                "Response headers:",
                *([indent(f"{name}: {value}", "  ") for name, value in headers.items()] or ["  (none)"]),
                "Response body:",
            ], body=raw)
            if 200 <= status < 300:
                return status, headers, json.loads(raw) if raw else None
            if status == 429 and attempt < 4:
                delay = retry_after(headers, 2 ** attempt)
                if deadline is None or time.monotonic() + delay < deadline:
                    time.sleep(delay)
                    continue
            detail = raw[:4096].decode(errors="replace")
            raise FabricError(f"{method} {url} returned HTTP {status}. {detail}", status=status)

    def operation(self, endpoint, body):
        status, headers, result = self.request("POST", endpoint, body)
        if status != 202:
            return result

        operation_id = headers.get("x-ms-operation-id")
        if not operation_id:
            location_parts = urlsplit(headers.get("Location", "")).path.split("/")
            if len(location_parts) == 4 and location_parts[:3] == ["", "v1", "operations"]:
                operation_id = location_parts[-1]
        if not operation_id:
            raise FabricError("Fabric accepted the request without an operation URL or ID.")
        state_url = f"/operations/{UUID(operation_id)}"

        deadline = time.monotonic() + self.operation_timeout
        try:
            while True:
                delay = retry_after(headers, 2)
                if time.monotonic() + delay >= deadline:
                    raise FabricError("Polling exceeded its timeout.")
                time.sleep(delay)
                _, headers, state = self.request("GET", state_url, deadline=deadline)
                if state["status"] == "Succeeded":
                    return self.request("GET", f"{state_url}/result", deadline=deadline)[2]
                if state["status"] not in {"NotStarted", "Running"}:
                    raise FabricError(f"Operation ended with {state['status']}. {state.get('error')}")
        except (FabricError, KeyError, ValueError) as error:
            raise FabricError(f"Fabric operation {state_url}: {error}") from error

    def list_all(self, endpoint):
        while endpoint:
            _, _, page = self.request("GET", endpoint)
            yield from page["value"]
            endpoint = page.get("continuationUri")

    def items(self, workspace, folder_id=None):
        query = {"recursive": "true"}
        if folder_id:
            query["rootFolderId"] = folder_id
        endpoint = f"/workspaces/{workspace}/items?{urlencode(query)}"
        return {item["id"]: item for item in self.list_all(endpoint)}

    def get_item(self, workspace, item_id):
        return self.request("GET", f"/workspaces/{workspace}/items/{item_id}")[2]

    def folder(self, workspace, folder_id):
        return self.request("GET", f"/workspaces/{workspace}/folders/{folder_id}")[2]

    def root_folder(self, workspace, name):
        endpoint = f"/workspaces/{workspace}/folders?recursive=false"
        return next((folder for folder in self.list_all(endpoint)
                     if folder["displayName"] == name and not folder.get("parentFolderId")), None)

    def resolve_folder(self, workspace, name_or_id, *, create=False):
        try:
            folder_id = str(UUID(name_or_id))
        except ValueError:
            folder_prefix([name_or_id])
            existing = self.root_folder(workspace, name_or_id)
            if existing is not None:
                return existing["id"]
            if not create:
                raise FabricError(f"Root folder {name_or_id!r} not found in workspace {workspace}.")
            try:
                _, _, created = self.request("POST", f"/workspaces/{workspace}/folders",
                                             {"displayName": name_or_id})
            except FabricError:
                existing = self.root_folder(workspace, name_or_id)
                if existing is None:
                    raise
                return existing["id"]
            return created["id"]
        return folder_id


def folder_chain(client, workspace, folder_id, cache):
    """Return (id, name) pairs starting at the workspace root."""
    chain = []
    seen = set()
    while folder_id:
        if folder_id in seen:
            raise FabricError(f"Circular folder hierarchy at {folder_id}.")
        seen.add(folder_id)
        if folder_id not in cache:
            cache[folder_id] = client.folder(workspace, folder_id)
        folder = cache[folder_id]
        chain.append((folder_id, folder["displayName"]))
        folder_id = folder.get("parentFolderId")
    return list(reversed(chain))


def folder_prefix(names):
    if any(not name.strip() or "/" in name or "\\" in name or name in {".", ".."} for name in names):
        raise FabricError("A folder name cannot be represented in a Fabric definition path.")
    return "".join(f"/{name}" for name in names)


def relative_definition_path(path, source_prefix):
    if not path.startswith(f"{source_prefix}/"):
        raise FabricError(f"Exported definition is outside the selected source folder: {path}.")
    return path[len(source_prefix):]


def item_records(export, source_items, source_prefix):
    platforms = {part["path"]: part for part in export["definitionParts"]
                 if part["path"].endswith("/.platform")}
    records = {}
    for entry in export["itemDefinitionsIndex"]:
        item = source_items[entry["id"]]
        root = entry["rootPath"]
        platform = platforms.get(f"{root}/.platform")
        if platform is None or platform["payloadType"] != "InlineBase64":
            raise FabricError(f"Missing inline .platform metadata for {root}.")
        try:
            metadata = json.loads(base64.b64decode(platform["payload"], validate=True))
            logical_id = str(UUID(metadata["config"]["logicalId"]))
        except (KeyError, TypeError, ValueError) as error:
            raise FabricError(f"Invalid .platform logical ID for {root}.") from error
        if logical_id in records:
            raise FabricError(f"Duplicate logical ID in export: {logical_id}.")
        records[logical_id] = {
            "source_id": item["id"],
            "source_folder": item.get("folderId"),
            "name": item["displayName"],
            "type": item["type"],
            "subfolders": list(PurePosixPath(relative_definition_path(root, source_prefix)).parts[1:-1]),
        }
    return records


def verify_destination(client, receipt):
    workspace = receipt["target_workspace"]
    target_folder = receipt["target_folder"]
    folders = {}
    for record in receipt["items"]:
        item = client.get_item(workspace, record["target_id"])
        if (item["type"], item["displayName"]) != (record["type"], record["name"]):
            raise FabricError(f"Destination item identity changed: {record['target_id']}.")
        chain = folder_chain(client, workspace, item.get("folderId"), folders)
        ancestors = [folder_id for folder_id, _ in chain]
        if target_folder not in ancestors:
            raise FabricError(f"Destination item is outside the target folder: {record['target_id']}.")
        subfolders = [name for _, name in chain[ancestors.index(target_folder) + 1:]]
        if subfolders != record["subfolders"]:
            raise FabricError(f"Destination item is in an unexpected subfolder: {record['target_id']}.")


def copy_items(client, args):
    if args.receipt.exists():
        raise FabricError(f"Receipt already exists: {args.receipt}.")
    if not args.receipt.parent.is_dir():
        raise FabricError(f"Receipt directory does not exist: {args.receipt.parent}.")

    source_folder = None
    source_prefix = ""
    if args.source_folder:
        source_folder = client.resolve_folder(args.source_workspace, args.source_folder)
        source_chain = folder_chain(client, args.source_workspace, source_folder, {})
        source_prefix = folder_prefix([name for _, name in source_chain])
    source_items = client.items(args.source_workspace, source_folder)
    selected = set(args.item_id)
    unknown = selected - source_items.keys()
    if unknown:
        raise FabricError(f"Selected items are missing from the source scope: {sorted(unknown)}.")
    if not source_items:
        print("The source selection contains no items.")
        return

    export_request = {"mode": "All"}
    if selected or source_folder:
        export_ids = selected or source_items.keys()
        export_request = {"mode": "Selective", "items": [{"id": item_id} for item_id in sorted(export_ids)]}
    export = client.operation(f"/workspaces/{args.source_workspace}/items/bulkExportDefinitions", export_request)
    exported_ids = {entry["id"] for entry in export["itemDefinitionsIndex"]}
    if export_request["mode"] == "Selective" and export_ids != exported_ids:
        missing = sorted(export_ids - exported_ids)
        extra = sorted(exported_ids - export_ids)
        raise FabricError(f"Export did not match the selection. Missing: {missing}. Unexpected: {extra}.")
    if export_request["mode"] == "All":
        for item_id in sorted(source_items.keys() - exported_ids):
            item = source_items[item_id]
            print(f"Skipped by Fabric export: {item['displayName']} ({item['type']}, {item_id})", file=sys.stderr)
    if not exported_ids:
        print("Fabric returned no exportable definitions.")
        return

    records = item_records(export, source_items, source_prefix)
    # Keep the paths relative to one another so that exported by-path references still resolve.
    parts = [{**part, "path": relative_definition_path(part["path"], source_prefix)}
             for part in export["definitionParts"]]
    target_folder = client.resolve_folder(args.target_workspace, args.target_folder, create=True)
    target_chain = folder_chain(client, args.target_workspace, target_folder, {})
    prefix = folder_prefix([name for _, name in target_chain])
    for part in parts:
        part["path"] = prefix + part["path"]
    imported = client.operation(f"/workspaces/{args.target_workspace}/items/bulkImportDefinitions", {
        "definitionParts": parts,
        "options": {"allowPairingByName": False},
    })
    for detail in imported["importItemDefinitionsDetails"]:
        logical_id = str(UUID(detail["itemLogicalId"]))
        if detail["operationStatus"] != "Succeeded" or logical_id not in records:
            raise FabricError(f"Unexpected or failed import result: {detail}.")
        record = records[logical_id]
        if "target_id" in record:
            raise FabricError(f"Duplicate import result for logical ID {logical_id}.")
        record["target_id"] = str(UUID(detail["itemId"]))
    if any("target_id" not in record for record in records.values()):
        raise FabricError("Fabric returned incomplete item-level import results.")

    receipt = {
        "source_workspace": args.source_workspace,
        "target_workspace": args.target_workspace,
        "target_folder": target_folder,
        "items": list(records.values()),
    }
    verify_destination(client, receipt)
    with args.receipt.open("x", encoding="utf-8") as file:
        json.dump(receipt, file, ensure_ascii=False, indent=2)
        file.write("\n")
    print(f"Verified {len(records)} destination item(s). Receipt: {args.receipt}")


def delete_source(client, receipt_path):
    with receipt_path.open(encoding="utf-8") as file:
        receipt = json.load(file)
    source = str(UUID(receipt["source_workspace"]))
    target = str(UUID(receipt["target_workspace"]))
    if source == target:
        raise FabricError("The source and target workspaces must differ.")
    receipt["target_workspace"] = target
    receipt["target_folder"] = str(UUID(receipt["target_folder"]))
    seen = set()
    for record in receipt["items"]:
        record["source_id"] = str(UUID(record["source_id"]))
        record["target_id"] = str(UUID(record["target_id"]))
        if record["source_id"] in seen or record["source_id"] == record["target_id"]:
            raise FabricError("Receipt contains a repeated source ID or an unchanged target ID.")
        seen.add(record["source_id"])
    verify_destination(client, receipt)

    pending = []
    for record in receipt["items"]:
        try:
            item = client.get_item(source, record["source_id"])
        except FabricError as error:
            if error.status != 404:
                raise
            print(f"Source item already absent: {record['source_id']}")
            continue
        if (item["displayName"], item["type"], item.get("folderId")) != (
            record["name"], record["type"], record["source_folder"],
        ):
            raise FabricError(f"Source item changed since export: {record['source_id']}.")
        pending.append(record["source_id"])

    for item_id in pending:
        try:
            client.request("DELETE", f"/workspaces/{source}/items/{item_id}")
        except FabricError as error:
            if error.status != 404:
                raise
            print(f"Source item already absent: {item_id}")
        else:
            print(f"Deleted source item: {item_id}")


def uuid_arg(value):
    try:
        return str(UUID(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"Expected a GUID: {value}") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-timeout", type=int, default=1800, metavar="SECONDS")
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR,
                        help="Directory for REST traces. Defaults to logs beside this script.")
    commands = parser.add_subparsers(dest="command", required=True)
    copy = commands.add_parser("copy", help="Export, import and verify item definitions.")
    copy.add_argument("--source-workspace", required=True, type=uuid_arg)
    copy.add_argument("--target-workspace", required=True, type=uuid_arg)
    copy.add_argument("--source-folder", help="Limit the copy to a root folder name or a folder GUID.")
    copy.add_argument("--target-folder", required=True,
                      help="Destination folder GUID, or a root folder name to find or create.")
    copy.add_argument("--item-id", type=uuid_arg, action="append", default=[],
                      help="Repeat for each item. The default is all definitions Fabric can export.")
    copy.add_argument("--receipt", required=True, type=Path)
    delete = commands.add_parser("delete-source", help="Delete source items after validating the migration.")
    delete.add_argument("--receipt", required=True, type=Path)
    args = parser.parse_args()
    if args.operation_timeout <= 0:
        parser.error("--operation-timeout must be positive.")
    if args.command == "copy" and args.source_workspace == args.target_workspace:
        parser.error("The source and target workspaces must differ.")
    try:
        log_dir = args.log_dir
        log_dir.mkdir(exist_ok=True, mode=0o700)
        resolved_log_dir = log_dir.resolve(strict=True)
        if resolved_log_dir.stat().st_mode & 0o022:
            raise FabricError(f"Trace directory is writable by other users: {log_dir}. Use --log-dir with a private directory.")
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=resolved_log_dir,
                                prefix=f"fabric-rest-{timestamp}-", suffix=".log",
                                delete=False) as trace_file:
            if os.fstat(trace_file.fileno()).st_mode & 0o077:
                raise FabricError(f"Trace file permissions are not private in {log_dir}. Use --log-dir on a filesystem that enforces file permissions.")
            print(f"REST API trace: {log_dir.absolute() / Path(trace_file.name).name}", flush=True)
            client = FabricClient(args.operation_timeout, trace_file=trace_file)
            if args.command == "copy":
                copy_items(client, args)
            else:
                delete_source(client, args.receipt)
    except (FabricError, OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
