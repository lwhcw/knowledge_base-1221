from fastapi import APIRouter

api_v1_router = APIRouter(prefix="/api/v1")

# Phase 1~3 将依次在此挂载：
# b_auth / b_users (M01), b_dict / c_dict (M02), b_docs (M03),
# b_chat / c_chat (M05/M06), common_images (M07), b_feedback / c_feedback (M08)
