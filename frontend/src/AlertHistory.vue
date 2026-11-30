<script setup>
import { onMounted, onUnmounted, ref } from 'vue'

const filters = [
  { value: 'all', label: '全部' },
  { value: 'active', label: '告警中' },
  { value: 'recovered', label: '已恢复' },
]
const kinds = {
  http_health: 'HTTP 健康检查',
  cpu: 'CPU 使用率',
  memory: '内存使用率',
  disk: '磁盘使用率',
  process: '进程内存',
}
const date = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium' })
const initialStatus = new URLSearchParams(window.location.search).get('status')
const selected = ref(filters.some(filter => filter.value === initialStatus) ? initialStatus : 'all')
const alerts = ref([])
const beforeId = ref(null)
const loading = ref(false)
const error = ref('')
let controller = null

async function load(cursor = null) {
  controller?.abort()
  const request = new AbortController()
  controller = request
  loading.value = true
  error.value = ''
  const url = new URL('../api/monitoring/alerts', window.location.href)
  url.searchParams.set('status', selected.value)
  if (cursor !== null) url.searchParams.set('before_id', String(cursor))
  try {
    const response = await fetch(url, { cache: 'no-store', signal: request.signal })
    const page = await response.json().catch(() => null)
    if (!response.ok || !Array.isArray(page?.items)) {
      throw new Error(page?.detail || '无法读取告警列表，请稍后重试。')
    }
    if (controller !== request) return
    alerts.value = cursor === null ? page.items : [...alerts.value, ...page.items]
    beforeId.value = page.next_before_id
  } catch (failure) {
    if (controller === request && failure.name !== 'AbortError') error.value = failure.message
  } finally {
    if (controller === request) loading.value = false
  }
}

function chooseFilter(status) {
  if (selected.value === status) return
  selected.value = status
  alerts.value = []
  beforeId.value = null
  const url = new URL(window.location.href)
  if (status === 'all') url.searchParams.delete('status')
  else url.searchParams.set('status', status)
  window.history.replaceState(null, '', url)
  load()
}

function title(alert) {
  return (alert.target || '本机') + ' · ' + (kinds[alert.kind] || alert.kind)
}

onMounted(() => load())
onUnmounted(() => controller?.abort())
</script>

<template>
  <div class="page-heading">
    <h1>告警列表</h1>
    <p>查看故障与恢复记录，直接打开关联的诊断报告。</p>
  </div>

  <section class="panel alert-history" aria-label="告警记录">
    <div class="alert-controls">
      <div class="alert-filters" role="group" aria-label="按告警状态筛选">
        <button
          v-for="filter in filters"
          :key="filter.value"
          type="button"
          :aria-pressed="selected === filter.value"
          @click="chooseFilter(filter.value)"
        >{{ filter.label }}</button>
      </div>
      <button class="secondary compact" type="button" :disabled="loading" @click="load()">刷新</button>
    </div>

    <p v-if="error" class="error alert-message" role="alert">{{ error }}</p>
    <p v-if="loading && !alerts.length" class="alert-message" role="status">正在读取告警记录…</p>

    <table v-if="alerts.length" class="alert-table" role="table" aria-label="告警记录">
      <thead>
        <tr role="row">
          <th scope="col">告警</th>
          <th scope="col">状态</th>
          <th scope="col">触发时间</th>
          <th scope="col">恢复时间</th>
          <th scope="col">诊断</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="alert in alerts" :key="alert.alert_id" role="row">
          <td class="alert-description" role="cell">
            <strong>{{ title(alert) }}</strong>
            <p v-if="alert.summary || alert.trigger_result">
              {{ [alert.summary, alert.trigger_result].filter(Boolean).join(' · ') }}
            </p>
          </td>
          <td class="alert-state" role="cell">
            <span class="status" :data-status="alert.status">{{ alert.status === 'active' ? '告警中' : '已恢复' }}</span>
          </td>
          <td class="alert-time" role="cell">
            <span class="mobile-label">触发时间</span>
            <time :datetime="alert.triggered_at">{{ date.format(new Date(alert.triggered_at)) }}</time>
          </td>
          <td class="alert-time" role="cell">
            <span class="mobile-label">恢复时间</span>
            <time v-if="alert.recovered_at" :datetime="alert.recovered_at">{{ date.format(new Date(alert.recovered_at)) }}</time>
            <span v-else class="no-task">—</span>
          </td>
          <td class="alert-action" role="cell">
            <a v-if="alert.task_id" :href="'./?task=' + alert.task_id" :aria-label="'查看告警 ' + alert.alert_id + ' 的诊断'">
              查看诊断
            </a>
            <span v-else class="no-task">暂无任务</span>
          </td>
        </tr>
      </tbody>
    </table>
    <div v-else-if="!loading && !error" class="alert-message" role="status">
      {{ selected === 'active' ? '当前没有活动告警。' : selected === 'recovered' ? '暂无已恢复的告警。' : '暂无告警记录。' }}
    </div>

    <div v-if="beforeId !== null && alerts.length" class="alert-footer">
      <button class="secondary compact" type="button" :disabled="loading" @click="load(beforeId)">
        {{ loading ? '正在加载…' : '加载更多' }}
      </button>
    </div>
  </section>
</template>
