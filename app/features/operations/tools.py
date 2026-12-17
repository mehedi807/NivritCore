from app.features.operations.schemas import (
    FileEdit,
    FileExport,
    FileImport,
    FileRemove,
    FileWrite,
    RunRequest,
)


def tool(name: str, description: str, parameters: dict) -> dict:
    return {"name": name, "description": description, "parameters": parameters}


path_parameters = {
    "type": "object",
    "properties": {"path": {"type": "string", "description": "File path relative to /workspace"}},
    "required": ["path"],
    "additionalProperties": False,
}
TOOLS = [
    tool(
        "run_code",
        "Execute Python, JavaScript, or Bash. Store files in /workspace to keep them between runs.",
        RunRequest.model_json_schema(),
    ),
    tool(
        "list_files",
        "List file paths, byte counts, and SHA-256 digests for this conversation.",
        {"type": "object", "properties": {}},
    ),
    tool("read_file", "Retrieve the contents of a file by its relative path.", path_parameters),
    tool("view_image", "Open a PNG, JPEG, GIF, WebP, or AVIF image.", path_parameters),
]
for name, description, model in (
    ("write_file", "Write UTF-8 text to a path, replacing any existing file there.", FileWrite),
    ("edit_file", "Replace an exact text match in a UTF-8 file. The match must be unique.", FileEdit),
    ("remove_file", "Delete a file by its relative path.", FileRemove),
    ("import_file", "Download a file over HTTPS and store it at the given path.", FileImport),
    ("export_file", "Upload the file at the given path using HTTPS PUT.", FileExport),
):
    schema = model.model_json_schema()
    del schema["properties"]["kind"]
    schema["required"].remove("kind")
    TOOLS.append(tool(name, description, schema))
