from app.features.operations.schemas import (
    FileEdit,
    FileGet,
    FileList,
    FileRead,
    FileRemove,
    FileView,
    FileWrite,
    RunRequest,
)


def tool(name: str, description: str, parameters: dict) -> dict:
    return {"name": name, "description": description, "parameters": parameters}


TOOLS = [
    tool(
        "run_code",
        "Execute Python, JavaScript, or Bash in /workspace/conversations/<id>. Writes persist even on failure. Use list_files to inspect changes and get_file for a file you want to deliver to the user.",
        RunRequest.model_json_schema(),
    ),
]
for name, description, model in (
    ("list_files", "List relative paths and sizes in the conversation directory. Use workspace scope for all user files.", FileList),
    ("read_file", "Read up to 1 MiB of UTF-8 text from a file in the selected directory.", FileRead),
    ("view_image", "Open a PNG, JPEG, GIF, WebP, or AVIF image up to 5 MiB in the selected directory. Only call this when the user explicitly asks you to inspect an image; never view files you generated or rendered yourself.", FileView),
    ("write_file", "Write UTF-8 text to a path, replacing any existing file there.", FileWrite),
    ("edit_file", "Replace an exact text match in a UTF-8 file. The match must be unique.", FileEdit),
    ("remove_file", "Delete a file by its relative path.", FileRemove),
    ("get_file", "Deliver a file from the selected directory to the user. Call this only for files intended for the user.", FileGet),
):
    schema = model.model_json_schema()
    del schema["properties"]["kind"]
    schema["required"].remove("kind")
    if "path" in schema["properties"]:
        schema["properties"]["path"]["description"] = "File path relative to the conversation directory or /workspace for workspace scope"
    TOOLS.append(tool(name, description, schema))
