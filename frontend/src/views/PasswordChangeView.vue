<script setup lang="ts">
import { Eye, EyeOff } from 'lucide'
import { MorphIcon } from 'morphicons/vue'
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError } from '@/lib/api'
import { notify } from '@/lib/notify'
import { useSessionStore } from '@/stores/session'

const session = useSessionStore()
const router = useRouter()
const currentPassword = ref('')
const newPassword = ref('')
const confirmPassword = ref('')
const showCurrent = ref(false)
const showNew = ref(false)
const showConfirm = ref(false)
const newInputRef = ref<HTMLInputElement | null>(null)
const confirmInputRef = ref<HTMLInputElement | null>(null)
const busy = ref(false)
const errorMessage = ref('')
const passwordTooShort = computed(() => newPassword.value.length > 0 && newPassword.value.length < 12)
const mismatch = computed(() => confirmPassword.value.length > 0 && newPassword.value !== confirmPassword.value)

watch([currentPassword, newPassword, confirmPassword], () => {
  if (errorMessage.value) errorMessage.value = ''
})

async function submit(): Promise<void> {
  if (busy.value) return
  if (newPassword.value.length < 12) {
    errorMessage.value = '新密码至少需要 12 个字符'
    newInputRef.value?.focus()
    return
  }
  if (newPassword.value !== confirmPassword.value) {
    errorMessage.value = '两次输入的新密码不一致，可点击右侧眼睛图标核对后重试'
    confirmInputRef.value?.focus()
    return
  }
  busy.value = true
  errorMessage.value = ''
  try {
    await session.changePassword(currentPassword.value, newPassword.value)
    notify.success('密码已更新')
    await router.replace('/')
  } catch (error) {
    errorMessage.value = error instanceof ApiError ? error.message : '密码修改失败'
    notify.error('密码修改失败', { description: errorMessage.value })
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <main class="auth-page">
    <section class="auth-card">
      <p class="eyebrow">SECURITY</p>
      <h1>设置您自己的密码</h1>
      <p class="auth-subtitle">这是临时密码的首次登录。修改完成前不能进入其他模块。</p>
      <form class="form-stack" @submit.prevent="submit">
        <label class="field">
          <span>当前临时密码</span>
          <span class="password-input">
            <input v-model="currentPassword" :type="showCurrent ? 'text' : 'password'" autocomplete="current-password" required />
            <button type="button" :aria-label="showCurrent ? '隐藏当前密码' : '显示当前密码'" :aria-pressed="showCurrent" @click="showCurrent = !showCurrent">
              <MorphIcon :icon="showCurrent ? EyeOff : Eye" :size="18" reduced-motion="user" aria-hidden="true" />
            </button>
          </span>
        </label>
        <label class="field">
          <span>新密码</span>
          <span class="password-input">
            <input ref="newInputRef" v-model="newPassword" :class="{ 'input-invalid': passwordTooShort }" :type="showNew ? 'text' : 'password'" autocomplete="new-password" minlength="12" required />
            <button type="button" :aria-label="showNew ? '隐藏新密码' : '显示新密码'" :aria-pressed="showNew" @click="showNew = !showNew">
              <MorphIcon :icon="showNew ? EyeOff : Eye" :size="18" reduced-motion="user" aria-hidden="true" />
            </button>
          </span>
          <small v-if="passwordTooShort" class="field-error">密码至少需要 12 个字符（当前 {{ newPassword.length }} / 12）</small>
          <small v-else>至少 12 个字符，可以使用密码短语。</small>
        </label>
        <label class="field">
          <span>再次输入新密码</span>
          <span class="password-input">
            <input ref="confirmInputRef" v-model="confirmPassword" :class="{ 'input-invalid': mismatch }" :type="showConfirm ? 'text' : 'password'" autocomplete="new-password" required />
            <button type="button" :aria-label="showConfirm ? '隐藏确认密码' : '显示确认密码'" :aria-pressed="showConfirm" @click="showConfirm = !showConfirm">
              <MorphIcon :icon="showConfirm ? EyeOff : Eye" :size="18" reduced-motion="user" aria-hidden="true" />
            </button>
          </span>
          <small v-if="mismatch" class="field-error">两次输入的密码不一致，可点右侧眼睛核对</small>
        </label>
        <p v-if="errorMessage" class="form-error" role="alert">{{ errorMessage }}</p>
        <button class="primary-button primary-button--full" type="submit" :disabled="busy">
          {{ busy ? '正在保存…' : '保存并继续' }}
        </button>
      </form>
    </section>
  </main>
</template>
