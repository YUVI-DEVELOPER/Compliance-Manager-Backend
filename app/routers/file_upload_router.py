from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, status

from app.schemas.file_upload_schema import ApiResponse
from app.services.file_upload_service import save_uploaded_document

router = APIRouter(tags=["file-upload"])


@router.post("/file-uploads/documents", response_model=ApiResponse, status_code=status.HTTP_201_CREATED)
async def document_file_upload(
    request: Request,
    file: UploadFile = File(...),
    category: str = Form(default="general"),
) -> dict[str, object]:
    data = await save_uploaded_document(request, file, category=category)
    return {
        "success": True,
        "message": "Document uploaded successfully",
        "data": data,
    }
