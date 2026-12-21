<!--
  C 端点踩自反馈弹窗组件（FeedbackDialog.vue）。

  所属模块：M10 C 端前台（对应 docs/specs/M08 §4.2 & M10 §3.7）
  核心职责：
    - 提供 5 个固定原因标签多选与补充说明输入；强制至少勾选 1 个原因标签才可提交（对齐后端 M08 校验）。
-->
<script setup lang="ts">
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { REASON_TAG_OPTIONS, type ReasonTagCode } from '@travel-kb/shared'
import { cFeedbackApi } from '@/api/cApi'

const props = defineProps<{
  modelValue: boolean
  messageId: string
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', val: boolean): void
  (e: 'submitted'): void
}>()

const selectedReasons = ref<ReasonTagCode[]>([])
const comment = ref('')
const submitting = ref(false)

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      selectedReasons.value = []
      comment.value = ''
    }
  }
)

function toggleReason(code: ReasonTagCode) {
  if (selectedReasons.value.includes(code)) {
    selectedReasons.value = selectedReasons.value.filter((c) => c !== code)
  } else {
    selectedReasons.value = [...selectedReasons.value, code]
  }
}

async function handleSubmit() {
  if (selectedReasons.value.length === 0) {
    ElMessage.warning('请至少选择一个不满意的原因标签')
    return
  }
  submitting.value = true
  try {
    await cFeedbackApi.submit({
      message_id: props.messageId,
      rating: 'down',
      reason_tags: selectedReasons.value,
      comment: comment.value.trim() || undefined,
    })
    ElMessage.success('感谢反馈，掌柜会持续完善资料')
    emit('submitted')
    emit('update:modelValue', false)
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    title="帮助掌柜改进回答"
    width="460px"
    :close-on-click-modal="!submitting"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="fb-tip">请选择不满意的原因（必选，可多选）：</div>
    <div class="fb-tags">
      <button
        v-for="item in REASON_TAG_OPTIONS"
        :key="item.code"
        type="button"
        class="fb-tag-btn"
        :class="{ active: selectedReasons.includes(item.code) }"
        @click="toggleReason(item.code)"
      >
        {{ item.label }}
      </button>
    </div>
    <el-input
      v-model="comment"
      type="textarea"
      :rows="3"
      maxlength="500"
      show-word-limit
      placeholder="补充说明（选填，例如：景区门票价格或开放时间已调整...）"
    />
    <template #footer>
      <el-button :disabled="submitting" @click="emit('update:modelValue', false)">取消</el-button>
      <el-button type="primary" :loading="submitting" @click="handleSubmit">提交反馈</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.fb-tip {
  font-size: 13px;
  color: #64748b;
  margin-bottom: 10px;
}
.fb-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 14px;
}
.fb-tag-btn {
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid #cbd5e1;
  background: #f8fafc;
  color: #334155;
  font-size: 12.5px;
  cursor: pointer;
  transition: all 0.15s ease;
}
.fb-tag-btn:hover {
  border-color: #0f766e;
  color: #0f766e;
}
.fb-tag-btn.active {
  background: #0f766e;
  border-color: #0f766e;
  color: #ffffff;
  font-weight: 600;
}
</style>
