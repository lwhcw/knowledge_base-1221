<!--
  M11 基础字典与账号管理页面（SystemSettingsPage.vue）。

  所属模块：M11 B 端后台（对应 docs/specs/M11 §3.5）
  核心职责：
    - Tab 1：目的地三级树（省/市/景区）CRUD 与别名维护。
    - Tab 2：五大旅游品类子标签增删改查。
    - Tab 3：账号管理（仅 `admin` 角色可见，支持新增/编辑角色/启停/重置密码，禁止禁用当前自己）。
-->
<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  CATEGORY_OPTIONS,
  type CategoryCode,
  type CategoryTagItem,
  type DestinationLevel,
  type DestinationNode,
} from '@travel-kb/shared'
import { bDictApi, bUsersApi } from '@/api/bApi'
import { useAuthStore } from '@/stores/auth'
import type { UserInfo, UserRole } from '@/types/admin'

const authStore = useAuthStore()
const activeTab = ref('destinations')

// Tab 1：目的地三级树
const destTree = ref<DestinationNode[]>([])
const destDialogOpen = ref(false)
const destSubmitting = ref(false)
const destEditId = ref<number | null>(null)
const destForm = reactive({
  name: '',
  parent_id: null as number | null,
  level: 'province' as DestinationLevel,
  aliasesText: '',
  sort_order: 0,
})

// Tab 2：品类子标签
const activeCategory = ref<CategoryCode>('scenic')
const categoryTags = ref<CategoryTagItem[]>([])
const newTagName = ref('')

// Tab 3：账号管理（仅 admin）
const users = ref<UserInfo[]>([])
const userDialogOpen = ref(false)
const userSubmitting = ref(false)
const userEditId = ref<number | null>(null)
const userForm = reactive({
  username: '',
  display_name: '',
  password: '',
  role: 'editor' as UserRole,
})

async function loadDestinations() {
  destTree.value = await bDictApi.getDestinationsTree()
}

function openCreateDest(parent: DestinationNode | null) {
  destEditId.value = null
  destForm.name = ''
  destForm.aliasesText = ''
  destForm.sort_order = 0
  if (!parent) {
    destForm.parent_id = null
    destForm.level = 'province'
  } else {
    destForm.parent_id = parent.id
    destForm.level = parent.level === 'province' ? 'city' : 'scenic'
  }
  destDialogOpen.value = true
}

function openEditDest(node: DestinationNode) {
  destEditId.value = node.id
  destForm.name = node.name
  destForm.parent_id = node.parent_id
  destForm.level = node.level
  destForm.aliasesText = (node.aliases ?? []).join('，')
  destForm.sort_order = node.sort_order ?? 0
  destDialogOpen.value = true
}

async function submitDest() {
  if (!destForm.name.trim()) {
    ElMessage.warning('请输入节点名称')
    return
  }
  const aliases = destForm.aliasesText
    .split(/[,，、\s]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  destSubmitting.value = true
  try {
    if (destEditId.value) {
      await bDictApi.updateDestination(destEditId.value, {
        name: destForm.name.trim(),
        aliases,
        sort_order: destForm.sort_order,
      })
      ElMessage.success('目的地已更新')
    } else {
      await bDictApi.createDestination({
        name: destForm.name.trim(),
        parent_id: destForm.parent_id,
        level: destForm.level,
        aliases,
        sort_order: destForm.sort_order,
      })
      ElMessage.success('目的地已新增')
    }
    destDialogOpen.value = false
    await loadDestinations()
  } finally {
    destSubmitting.value = false
  }
}

async function deleteDest(node: DestinationNode) {
  try {
    await ElMessageBox.confirm(`确定删除目的地「${node.name}」吗？`, '删除确认', { type: 'warning' })
    await bDictApi.deleteDestination(node.id)
    ElMessage.success('已删除目的地')
    await loadDestinations()
  } catch {
    // 取消或被占用报错已由拦截器提示
  }
}

async function loadCategoryTags() {
  categoryTags.value = await bDictApi.listCategoryTags(activeCategory.value)
}

async function addCategoryTag() {
  if (!newTagName.value.trim()) return
  await bDictApi.createCategoryTag({
    category: activeCategory.value,
    tag_name: newTagName.value.trim(),
  })
  newTagName.value = ''
  ElMessage.success('子标签已添加')
  await loadCategoryTags()
}

async function removeCategoryTag(tag: CategoryTagItem) {
  await bDictApi.deleteCategoryTag(tag.id)
  ElMessage.success('已删除子标签')
  await loadCategoryTags()
}

async function loadUsers() {
  if (!authStore.isAdmin) return
  const page = await bUsersApi.list({ page: 1, page_size: 100 })
  users.value = page.items ?? []
}

function openCreateUser() {
  userEditId.value = null
  userForm.username = ''
  userForm.display_name = ''
  userForm.password = ''
  userForm.role = 'editor'
  userDialogOpen.value = true
}

function openEditUser(u: UserInfo) {
  userEditId.value = u.id
  userForm.username = u.username
  userForm.display_name = u.display_name
  userForm.role = u.role
  userDialogOpen.value = true
}

async function submitUser() {
  userSubmitting.value = true
  try {
    if (userEditId.value) {
      await bUsersApi.update(userEditId.value, {
        display_name: userForm.display_name.trim(),
        role: userForm.role,
      })
      ElMessage.success('账号信息已更新')
    } else {
      await bUsersApi.create({
        username: userForm.username.trim(),
        display_name: userForm.display_name.trim(),
        password: userForm.password,
        role: userForm.role,
      })
      ElMessage.success('账号已创建')
    }
    userDialogOpen.value = false
    await loadUsers()
  } finally {
    userSubmitting.value = false
  }
}

async function toggleUserStatus(u: UserInfo, enabled: boolean) {
  await bUsersApi.setStatus(u.id, enabled ? 1 : 0)
  u.status = enabled ? 1 : 0
  ElMessage.success(enabled ? '已启用账号' : '已禁用账号')
}

async function resetUserPwd(u: UserInfo) {
  try {
    const { value } = await ElMessageBox.prompt(`请输入 ${u.username} 的新密码（至少 8 位）`, '重置密码', {
      inputType: 'password',
      inputValidator: (v) => (v && v.length >= 8 ? true : '密码长度不少于 8 位'),
    })
    await bUsersApi.resetPassword(u.id, value)
    ElMessage.success('密码已重置')
  } catch {
    // 取消
  }
}

onMounted(async () => {
  await Promise.allSettled([loadDestinations(), loadCategoryTags(), loadUsers()])
})
</script>

<template>
  <div class="b-card">
    <el-tabs v-model="activeTab">
      <!-- Tab 1：目的地字典 -->
      <el-tab-pane label="目的地三级字典" name="destinations">
        <div style="margin-bottom: 12px">
          <el-button type="primary" size="small" @click="openCreateDest(null)">+ 新增省级目的地</el-button>
        </div>
        <el-tree :data="destTree" node-key="id" default-expand-all :expand-on-click-node="false">
          <template #default="{ data }">
            <div class="sys-tree-row">
              <div>
                <strong>{{ data.name }}</strong>
                <el-tag size="small" type="info" style="margin-left: 6px">{{ data.level }}</el-tag>
                <span v-if="data.aliases?.length" style="font-size: 12px; color: #94a3b8; margin-left: 8px">
                  别名：{{ data.aliases.join('、') }}
                </span>
              </div>
              <div style="display: flex; gap: 6px">
                <el-button v-if="data.level !== 'scenic'" size="small" link type="primary" @click="openCreateDest(data)">
                  + 子级
                </el-button>
                <el-button size="small" link type="primary" @click="openEditDest(data)">编辑</el-button>
                <el-button size="small" link type="danger" @click="deleteDest(data)">删除</el-button>
              </div>
            </div>
          </template>
        </el-tree>
      </el-tab-pane>

      <!-- Tab 2：五大品类子标签 -->
      <el-tab-pane label="五大品类子标签" name="tags">
        <div style="display: flex; gap: 16px">
          <div style="width: 160px; display: flex; flex-direction: column; gap: 6px">
            <el-button
              v-for="c in CATEGORY_OPTIONS"
              :key="c.code"
              :type="activeCategory === c.code ? 'primary' : undefined"
              @click="((activeCategory = c.code), loadCategoryTags())"
            >
              {{ c.label }}
            </el-button>
          </div>
          <div style="flex: 1">
            <div style="display: flex; gap: 8px; margin-bottom: 12px">
              <el-input v-model="newTagName" placeholder="输入新子标签名称" style="width: 240px" />
              <el-button type="primary" @click="addCategoryTag">新增子标签</el-button>
            </div>
            <div style="display: flex; flex-wrap: wrap; gap: 8px">
              <el-tag
                v-for="tag in categoryTags"
                :key="tag.id"
                closable
                size="large"
                @close="removeCategoryTag(tag)"
              >
                {{ tag.tag_name }}
              </el-tag>
              <el-empty v-if="categoryTags.length === 0" description="暂无子标签" :image-size="64" />
            </div>
          </div>
        </div>
      </el-tab-pane>

      <!-- Tab 3：账号管理（仅 admin 可见） -->
      <el-tab-pane v-if="authStore.isAdmin" label="账号管理" name="users">
        <div style="margin-bottom: 12px">
          <el-button type="primary" size="small" @click="openCreateUser">+ 新增账号</el-button>
        </div>
        <el-table :data="users" border stripe>
          <el-table-column prop="username" label="用户名" width="150" />
          <el-table-column prop="display_name" label="显示名" width="160" />
          <el-table-column prop="role" label="角色" width="110" />
          <el-table-column label="启用" width="90">
            <template #default="{ row }">
              <el-switch
                :model-value="row.status === 1"
                :disabled="row.id === authStore.user?.id"
                @update:model-value="(v: string | number | boolean) => toggleUserStatus(row, Boolean(v))"
              />
            </template>
          </el-table-column>
          <el-table-column prop="last_login_at" label="最后登录时间" />
          <el-table-column label="操作" width="180">
            <template #default="{ row }">
              <el-button size="small" link type="primary" @click="openEditUser(row)">编辑</el-button>
              <el-button size="small" link type="warning" @click="resetUserPwd(row)">重置密码</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>
    </el-tabs>

    <!-- 目的地新增/编辑弹窗 -->
    <el-dialog v-model="destDialogOpen" :title="destEditId ? '编辑目的地' : '新增目的地'" width="440px">
      <el-form label-width="80px">
        <el-form-item label="名称"><el-input v-model="destForm.name" /></el-form-item>
        <el-form-item label="别名"><el-input v-model="destForm.aliasesText" placeholder="逗号分隔，如：大理州, 苍洱" /></el-form-item>
        <el-form-item label="排序"><el-input-number v-model="destForm.sort_order" :min="0" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="destSubmitting" @click="destDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="destSubmitting" @click="submitDest">保存</el-button>
      </template>
    </el-dialog>

    <!-- 账号新增/编辑弹窗 -->
    <el-dialog v-model="userDialogOpen" :title="userEditId ? '编辑账号' : '新增账号'" width="440px">
      <el-form label-width="80px">
        <el-form-item v-if="!userEditId" label="用户名"><el-input v-model="userForm.username" /></el-form-item>
        <el-form-item label="显示名"><el-input v-model="userForm.display_name" /></el-form-item>
        <el-form-item v-if="!userEditId" label="初始密码">
          <el-input v-model="userForm.password" type="password" show-password />
        </el-form-item>
        <el-form-item label="角色">
          <el-select v-model="userForm.role" style="width: 100%">
            <el-option label="管理员 (admin)" value="admin" />
            <el-option label="运营编辑 (editor)" value="editor" />
            <el-option label="普通员工 (staff)" value="staff" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="userSubmitting" @click="userDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="userSubmitting" @click="submitUser">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.sys-tree-row {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-right: 12px;
}
</style>
