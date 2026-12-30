import { ref } from 'vue'

const PIN_PREFIX = 'fcc:pinned-apps:v1:'
const GROUP_PREFIX = 'fcc:collapsed-groups:v1:'

const activeUserKey = ref<string>('anon')
const pinnedIds = ref<string[]>([])
const collapsedGroups = ref<Record<string, boolean>>({})

function readJson<T>(storageKey: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(storageKey)
    if (!raw) return fallback
    return JSON.parse(raw) as T
  } catch {
    return fallback
  }
}

function writeJson(storageKey: string, value: unknown): void {
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(value))
  } catch {
    // Ignore restricted storage contexts.
  }
}

export function syncAppPreferencesForUser(userId: string | undefined | null): void {
  const key = userId ? String(userId) : 'anon'
  activeUserKey.value = key
  const savedPins = readJson<unknown>(PIN_PREFIX + key, [])
  pinnedIds.value = Array.isArray(savedPins) ? savedPins.map(String) : []
  const savedGroups = readJson<unknown>(GROUP_PREFIX + key, {})
  collapsedGroups.value =
    savedGroups && typeof savedGroups === 'object' && !Array.isArray(savedGroups)
      ? (savedGroups as Record<string, boolean>)
      : {}
}

export function useAppPreferences() {
  function isPinned(definitionId: string): boolean {
    return pinnedIds.value.includes(definitionId)
  }

  function togglePin(definitionId: string): void {
    const idx = pinnedIds.value.indexOf(definitionId)
    if (idx >= 0) {
      pinnedIds.value = pinnedIds.value.filter((id) => id !== definitionId)
    } else {
      pinnedIds.value = [...pinnedIds.value, definitionId]
    }
    writeJson(PIN_PREFIX + activeUserKey.value, pinnedIds.value)
  }

  function isGroupCollapsed(groupName: string): boolean {
    return Boolean(collapsedGroups.value[groupName])
  }

  function toggleGroup(groupName: string): void {
    collapsedGroups.value = {
      ...collapsedGroups.value,
      [groupName]: !collapsedGroups.value[groupName],
    }
    writeJson(GROUP_PREFIX + activeUserKey.value, collapsedGroups.value)
  }

  return {
    pinnedIds,
    collapsedGroups,
    isPinned,
    togglePin,
    isGroupCollapsed,
    toggleGroup,
  }
}
