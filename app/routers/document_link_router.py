import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.document_link_schema import ApiResponse, DocumentLinkCreate, DocumentLinkUpdate
from app.services.document_link_service import (
    create_document_for_asset,
    create_document_for_release,
    delete_document_link,
    get_document_link_by_id,
    get_documents_by_asset,
    get_documents_by_release,
    update_document_link,
)

router = APIRouter(tags=["document-link"])


@router.get("/asset/{asset_id}/documents", response_model=ApiResponse)
async def asset_document_list(asset_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict[str, object]:
    data = await get_documents_by_asset(db, asset_id)
    return {
        "success": True,
        "message": "Document links fetched successfully",
        "data": data,
    }


@router.post("/asset/{asset_id}/documents", response_model=ApiResponse, status_code=status.HTTP_201_CREATED)
async def asset_document_create(
    asset_id: uuid.UUID,
    payload: DocumentLinkCreate,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    data = await create_document_for_asset(db, asset_id, payload)
    return {
        "success": True,
        "message": "Document link created successfully",
        "data": data,
    }


@router.get("/release/{release_id}/documents", response_model=ApiResponse)
async def release_document_list(release_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict[str, object]:
    data = await get_documents_by_release(db, release_id)
    return {
        "success": True,
        "message": "Document links fetched successfully",
        "data": data,
    }


@router.post("/release/{release_id}/documents", response_model=ApiResponse, status_code=status.HTTP_201_CREATED)
async def release_document_create(
    release_id: uuid.UUID,
    payload: DocumentLinkCreate,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    data = await create_document_for_release(db, release_id, payload)
    return {
        "success": True,
        "message": "Document link created successfully",
        "data": data,
    }


@router.get("/document-link/{document_link_id}", response_model=ApiResponse)
async def document_link_detail(document_link_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict[str, object]:
    data = await get_document_link_by_id(db, document_link_id)
    return {
        "success": True,
        "message": "Document link fetched successfully",
        "data": data,
    }


@router.put("/document-link/{document_link_id}", response_model=ApiResponse)
async def document_link_update(
    document_link_id: uuid.UUID,
    payload: DocumentLinkUpdate,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    data = await update_document_link(db, document_link_id, payload)
    return {
        "success": True,
        "message": "Document link updated successfully",
        "data": data,
    }


@router.delete("/document-link/{document_link_id}", response_model=ApiResponse)
async def document_link_delete(document_link_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict[str, object]:
    await delete_document_link(db, document_link_id)
    return {
        "success": True,
        "message": "Document link deleted successfully",
        "data": {"document_link_id": document_link_id},
    }
