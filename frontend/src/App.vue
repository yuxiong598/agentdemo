<script setup>
import { computed } from 'vue'
import AlertHistory from './AlertHistory.vue'
import HealthOverview from './HealthOverview.vue'
import { useDiagnosis } from './useDiagnosis.js'

const navigation = new URLSearchParams(window.location.search)
const view = navigation.has('task') ? 'diagnosis' : navigation.get('view')
const showDiagnosis = view === 'diagnosis'
const showOverview = view === 'health'
const showAlerts = !showDiagnosis && !showOverview

const {
  question, lookupId, openedId, task, findingTask, submitting,
  taskError, submitError, streamState, openTask, submit,
} = useDiagnosis()

const statusLabels = {
  running: '运行中', succeeded: '已完成', failed: '失败',
  timed_out: '超时', cancelled: '已取消', interrupted: '已中断',
}
const eventLabels = {
  task_started: '任务开始', alert_snapshot: '原始 HTTP 探测',
  model_started: '模型开始分析', model_finished: '模型分析结束',
  tool_started: '执行工具', tool_finished: '工具返回',
  knowledge_source: '知识库参考',
  task_finished: '任务结束',
}
const toolLabels = {
  check_http_health: 'HTTP 健康检查',
  get_docker_status: 'Docker 容器状态',
  get_docker_logs: 'Docker 容器日志',
  get_service_status: 'systemd 服务状态',
  get_service_logs: 'journal 日志',
  get_memory: '内存',
  get_cpu: 'CPU',
  get_disk: '磁盘',
  get_top_memory_processes: '进程内存',
  get_system_info: '系统信息',
}
const outcomeLabels = {
  succeeded: '成功', failed: '失败', timed_out: '超时', cancelled: '已取消',
}
const streamLabels = {
  connecting: '正在连接', live: '实时更新', retrying: '正在重连', offline: '连接已中断',
}
const fullDate = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium' })
const clock = new Intl.DateTimeFormat('zh-CN', { timeStyle: 'medium' })
const number = new Intl.NumberFormat('zh-CN')
const toolCount = computed(() => task.value?.events.filter(event => event.kind === 'tool_finished').length ?? 0)
const displayStatus = computed(() => {
  const last = task.value?.events.at(-1)
  return last?.kind === 'task_finished' ? last.details.status : task.value?.status
})
const latestFailure = computed(() => {
  const last = task.value?.events.at(-1)
  return task.value?.error || (last?.kind === 'task_finished' ? last.details.error : null)
})
const usageLabel = computed(() => {
  if (task.value?.usage) return number.format(task.value.usage.total_tokens)
  return displayStatus.value === 'running' ? '计量中' : '未知'
})
const hasFindings = computed(() => {
  const report = task.value?.report
  return Boolean(report && (
    report.observations.length || report.possible_causes.length || report.verification_steps.length
  ))
})

function eventTitle(event) {
  if (event.details.tool && event.kind.startsWith('tool_')) {
    return toolLabels[event.details.tool] || event.details.tool
  }
  return eventLabels[event.kind] || event.kind
}

function eventSummary(event) {
  const detail = event.details
  if (event.kind === 'knowledge_source') return detail.path + ' · ' + detail.section
  if (event.kind === 'alert_snapshot') {
    const result = detail.status_code == null
      ? (detail.error === 'timeout' ? '请求超时' : '连接失败')
      : 'HTTP ' + detail.status_code
    return detail.target + ' · ' + result
  }
  if (event.kind === 'tool_started' || event.kind === 'task_started') {
    return event.kind === 'tool_started' ? '采集中' : ''
  }
  if (event.kind.startsWith('model_')) {
    if (event.kind === 'model_started') return '第 ' + detail.round + ' 轮'
    const outcome = outcomeLabels[detail.status] || '已结束'
    const usage = detail.usage ? number.format(detail.usage.total_tokens) + ' Token' : '用量未知'
    return '第 ' + detail.round + ' 轮 · ' + outcome + ' · ' + usage
  }
  if (event.kind === 'task_finished') return statusLabels[detail.status] || ''
  if (event.kind === 'tool_finished') {
    if (detail.result?.error) return detail.result.error
    const result = detail.result
    if (result?.status_code != null) return [result.target, 'HTTP ' + result.status_code].filter(Boolean).join(' · ')
    if (detail.tool === 'get_docker_status' && result?.containers?.length) {
      return result.containers.map(container => container.name + ' · ' + container.status).join(' / ')
    }
    if (detail.tool === 'get_docker_logs' && result?.containers?.length) {
      return result.target + ' · ' + result.containers.length + ' 个容器'
    }
    return outcomeLabels[detail.status] || ''
  }
  return ''
}

function evidenceId(event) {
  return ['tool_finished', 'alert_snapshot', 'knowledge_source'].includes(event.kind) && event.details.evidence_id
}

function eventPayload(event) {
  if (event.kind === 'alert_snapshot' || event.kind === 'knowledge_source') return event.details
  if (event.kind === 'tool_finished') return event.details.result
  return null
}

function showEvidence(id) {
  const entry = document.getElementById('evidence-' + id)
  if (entry) {
    entry.open = true
    entry.scrollIntoView({ block: 'nearest' })
    entry.querySelector('summary')?.focus()
  }
}
</script>

<template>
  <header class="topbar">
    <div class="topbar-inner">
      <a class="brand" href="./" aria-label="OpsAgent 控制台首页">
        <span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span>
        <span>OpsAgent</span>
      </a>
      <nav class="topbar-nav" aria-label="控制台导航">
        <a href="./" :aria-current="showAlerts ? 'page' : undefined">告警列表</a>
        <a href="./?view=health" :aria-current="showOverview ? 'page' : undefined">健康概览</a>
        <a href="./?view=diagnosis" :aria-current="showDiagnosis ? 'page' : undefined">诊断任务</a>
      </nav>
      <a class="api-link" href="../docs">API 文档</a>
    </div>
  </header>

  <main class="page">
    <AlertHistory v-if="showAlerts" />
    <HealthOverview v-if="showOverview" />
    <div v-if="showDiagnosis" class="page-heading">
      <h1>诊断控制台</h1>
      <p>发起手动排查，或打开告警邮件里的诊断任务。</p>
    </div>

    <div v-if="showDiagnosis" class="workspace">
      <aside class="actions" aria-label="诊断操作">
        <section class="panel form-panel">
          <h2>发起诊断</h2>
          <form @submit.prevent="submit">
            <label for="question">排查内容</label>
            <textarea
              id="question"
              v-model="question"
              rows="4"
              maxlength="1000"
              placeholder="例如，检查 web 服务为什么返回 503"
              required
            ></textarea>
            <button class="primary" type="submit" :disabled="submitting || !question.trim()">
              {{ submitting ? '正在提交…' : '开始诊断' }}
            </button>
            <p v-if="submitError" class="error" role="alert">{{ submitError }}</p>
          </form>
        </section>

        <section class="panel form-panel">
          <h2>查看已有任务</h2>
          <form @submit.prevent="openTask(lookupId)">
            <label for="task-id">任务 ID</label>
            <input
              id="task-id"
              v-model="lookupId"
              type="text"
              placeholder="粘贴任务 ID"
              autocomplete="off"
              spellcheck="false"
              required
            />
            <button class="secondary" type="submit" :disabled="findingTask || !lookupId.trim()">
              {{ findingTask ? '正在加载…' : '打开任务' }}
            </button>
          </form>
        </section>
      </aside>

      <section aria-label="诊断详情" class="detail">
        <div v-if="taskError" class="error-banner" role="alert">
          <span>{{ taskError }}</span>
          <button v-if="openedId && !findingTask" class="secondary compact" @click="openTask(openedId)">
            重新加载
          </button>
        </div>

        <div v-if="!task" class="panel empty">
          <span class="empty-mark" aria-hidden="true"><i></i><i></i><i></i></span>
          <h2>{{ findingTask ? '正在加载任务' : '任务详情' }}</h2>
          <p v-if="!findingTask">任务的执行进度、取证结果和诊断报告会显示在这里。</p>
        </div>

        <template v-else>
          <section class="panel task-header">
            <div class="task-heading">
              <div>
                <p class="task-source">
                  {{ task.source === 'alert' ? '自动告警' : '手动诊断' }}<span v-if="task.alert_id"> · 告警 {{ task.alert_id }}</span>
                </p>
                <h2>任务详情</h2>
              </div>
              <span class="status" :data-status="displayStatus" role="status">{{ statusLabels[displayStatus] }}</span>
            </div>
            <code class="task-id">{{ task.task_id }}</code>
            <dl class="task-meta">
              <div><dt>开始时间</dt><dd>{{ fullDate.format(new Date(task.started_at)) }}</dd></div>
              <div><dt>工具调用</dt><dd>{{ toolCount }} 次</dd></div>
              <div><dt>Token 用量</dt><dd>{{ usageLabel }}</dd></div>
            </dl>
            <p v-if="latestFailure" class="error" role="alert">{{ latestFailure }}</p>
          </section>

          <section v-if="task.report || task.answer" class="panel report">
            <h2>诊断报告</h2>
            <template v-if="hasFindings">
              <div v-if="task.report.observations.length" class="report-section">
                <h3>观察结果</h3>
                <ul><li v-for="(item, index) in task.report.observations" :key="index">{{ item }}</li></ul>
              </div>
              <div v-if="task.report.possible_causes.length" class="report-section">
                <h3>可能原因</h3>
                <ul>
                  <li v-for="(cause, index) in task.report.possible_causes" :key="index">
                    {{ cause.description }}
                    <button
                      v-for="id in cause.evidence_ids"
                      :key="id"
                      :aria-label="'查看证据 ' + id"
                      class="evidence-link"
                      type="button"
                      @click="showEvidence(id)"
                    >{{ id }}</button>
                  </li>
                </ul>
              </div>
              <div v-if="task.report.verification_steps.length" class="report-section">
                <h3>后续验证</h3>
                <ol><li v-for="(step, index) in task.report.verification_steps" :key="index">{{ step }}</li></ol>
              </div>
            </template>
            <p v-else class="answer">{{ task.answer }}</p>
            <div v-if="task.report?.sources?.length" class="report-section">
              <h3>参考手册</h3>
              <ul>
                <li v-for="source in task.report.sources" :key="source.evidence_id">
                  <button class="evidence-link" type="button" @click="showEvidence(source.evidence_id)">
                    {{ source.evidence_id }}
                  </button>
                  {{ source.path }} · {{ source.section }}
                </li>
              </ul>
            </div>
          </section>

          <section class="panel timeline">
            <div class="timeline-heading">
              <h2>执行时间线</h2>
              <span class="stream" role="status">{{ streamLabels[streamState] }}</span>
            </div>
            <p v-if="!task.events.length" class="subtle">等待第一条任务事件。</p>
            <ol v-else class="events">
              <li v-for="event in task.events" :key="event.sequence" class="event">
                <time :datetime="event.occurred_at">{{ clock.format(new Date(event.occurred_at)) }}</time>
                <div class="event-body">
                  <h3>{{ eventTitle(event) }}</h3>
                  <p v-if="eventSummary(event)">{{ eventSummary(event) }}</p>
                  <details
                    v-if="eventPayload(event)"
                    :id="evidenceId(event) ? 'evidence-' + evidenceId(event) : undefined"
                    class="evidence"
                  >
                    <summary>查看证据<span v-if="evidenceId(event)"> · {{ evidenceId(event) }}</span></summary>
                    <div v-if="event.details.tool === 'get_docker_logs' && event.details.result?.containers">
                      <p v-if="event.details.result.since && event.details.result.until" class="log-window">
                        {{ fullDate.format(new Date(event.details.result.since)) }}
                        至 {{ fullDate.format(new Date(event.details.result.until)) }}
                      </p>
                      <div v-for="log in event.details.result.containers" :key="log.container_id || log.container">
                        <p class="log-source">{{ log.container }}</p>
                        <pre>{{ log.error || log.excerpt || '该时段没有容器日志。' }}</pre>
                      </div>
                    </div>
                    <pre v-else-if="event.kind === 'knowledge_source'">{{ event.details.text }}</pre>
                    <pre v-else>{{ JSON.stringify(eventPayload(event), null, 2) }}</pre>
                  </details>
                </div>
              </li>
            </ol>
            <button
              v-if="streamState === 'offline'"
              class="secondary compact"
              @click="openTask(openedId, { updateUrl: false, keepTask: true })"
            >重新连接</button>
          </section>
        </template>
      </section>
    </div>
  </main>
</template>
