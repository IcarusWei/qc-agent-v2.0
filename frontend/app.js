/* -*- coding: utf-8 -*-
 * app.js —— 免构建 Vue3 SPA（复核工作台 / 看板 / 申诉 / 个人视图 / 双受众报告）。
 *
 * 视图（按 RBAC 角色渲染菜单，§9.1/§9.3）：
 *   - Dashboard     统计看板（ECharts：风险分布 / 批次状态 / 待办）
 *   - 通话列表      通话查询（operator 后端个人视图过滤；详情含证据链+对话轮次高亮）
 *   - 复核工作台    节点④ 待办回填（候选择一/误报放行/补充免责/人工定级/意见）
 *   - 日批发布件    节点⑥ 审核（approve/reject 驳回必填问题点+意见）+ 主管手动发布
 *   - 申诉          operator 发起 / 主管终审（overturn 改判 / maintain 维持）
 *   - 规则速查      规则目录（业务名称/等级/判定标准）
 * 登录：POST /api/auth/login → JWT 存 localStorage（session_id 随 token 携带）。
 */
const { createApp, ref, reactive, computed, onMounted, watch } = Vue;
const { ElMessage, ElMessageBox } = ElementPlus;

/* ==================== API 封装（Bearer + 401 回登录） ==================== */
const API = {
  token: localStorage.getItem('qc_token') || '',
  user: JSON.parse(localStorage.getItem('qc_user') || 'null'),
  async call(method, url, body) {
    const opts = { method, headers: { 'Content-Type': 'application/json' } };
    if (this.token) opts.headers['Authorization'] = 'Bearer ' + this.token;
    if (body) opts.body = JSON.stringify(body);
    const res = await fetch(url, opts);
    if (res.status === 401) { this.logout(); throw new Error('未登录或会话过期'); }
    if (!res.ok) {
      const e = await res.json().catch(() => ({}));
      throw new Error(e.detail || res.statusText);
    }
    return res.json();
  },
  get: (u) => API.call('GET', u),
  post: (u, b) => API.call('POST', u, b),
  login(username, password) {
    return this.call('POST', '/api/auth/login', { username, password });
  },
  logout() {
    this.token = ''; this.user = null;
    localStorage.removeItem('qc_token'); localStorage.removeItem('qc_user');
  },
};

/* ==================== 角色元数据（§9.3 五角色） ==================== */
const ROLE_META = {
  operator:   { label: '业务员', type: 'success' },
  qc:         { label: '质检员', type: 'primary' },
  qc_lead:    { label: '质检主管', type: 'warning' },
  compliance: { label: '合规运营', type: 'info' },
  admin:      { label: '系统管理员', type: 'danger' },
};
const RISK_LABEL = {
  high: ['高风险', 'danger'], medium: ['中风险', 'warning'],
  qualified: ['合格', 'success'], 'n/a': ['未判定', 'info'],
};
const STATE_LABEL = {
  queued: '已入队', inspecting: '判定中', passed: '免复核直通',
  reviewed: '复核完成', appeal_resolved: '申诉已改判',
};

/* ==================== 应用模板（顶栏 + 菜单 + 视图容器） ==================== */
const APP_TMPL = `
<el-container style="height:100%">
  <el-header height="54px" style="background:#1f2d3d; display:flex; align-items:center; color:#fff;">
    <b style="font-size:16px; margin-right:24px;">📞 电话审核全量质检 Agent <el-tag size="small" effect="plain">V2.1</el-tag></b>
    <el-menu v-if="logged" :default-active="view" mode="horizontal" background-color="#1f2d3d"
             text-color="#c0c4cc" active-text-color="#ffd04b" style="flex:1; border-bottom:none;"
             @select="v => view = v">
      <el-menu-item v-for="m in menus" :key="m.key" :index="m.key">{{ m.title }}</el-menu-item>
    </el-menu>
    <div v-if="logged" style="display:flex; align-items:center; gap:10px;">
      <el-tag :type="roleMeta.type" size="small">{{ roleMeta.label }}</el-tag>
      <span style="font-size:13px;">{{ API.user && API.user.display_name }}</span>
      <el-button size="small" text style="color:#ffd04b" @click="doLogout">退出</el-button>
    </div>
  </el-header>
  <el-main style="padding:0;">
    <!-- 登录页 -->
    <div v-if="!logged" class="login-box">
      <el-card>
        <template #header><b>登录 · Demo 账号</b></template>
        <el-form label-width="72px">
          <el-form-item label="用户名"><el-input v-model="loginForm.username" placeholder="qc_zhang / qc_lead / agt_007 / comp_wang / admin"/></el-form-item>
          <el-form-item label="密码"><el-input v-model="loginForm.password" type="password" @keyup.enter="doLogin"/></el-form-item>
          <el-button type="primary" style="width:100%" :loading="loginForm.busy" @click="doLogin">登录</el-button>
          <p style="font-size:12px; color:#909399; line-height:1.8; margin-top:12px;">
            Demo 密码：业务员/质检员/主管/合规 = demo123；admin = admin123。
            角色权限：业务员=个人视图+申诉；质检员=复核；主管=发布审核+申诉终审；合规=对外只读。</p>
        </el-form>
      </el-card>
    </div>
    <div v-else class="page">
      <dashboard-view v-if="view==='dashboard'" :can="canDash"/>
      <calls-view v-if="view==='calls'"/>
      <review-view v-if="view==='review'"/>
      <reports-view v-if="view==='reports'"/>
      <appeals-view v-if="view==='appeals'"/>
      <rules-view v-if="view==='rules'"/>
    </div>
  </el-main>
</el-container>`;

/* ==================== 各视图组件 ==================== */

/* —— Dashboard（ECharts 统计）—— */
const DashboardView = {
  props: ['can'],
  template: `
  <el-card v-if="can" shadow="never">
    <template #header><b>📊 统计看板</b></template>
    <el-row :gutter="16">
      <el-col :span="6"><div class="kv"><b>通话总数</b>：{{ d.total_calls }}<br><b>待申诉终审</b>：{{ d.appeals_pending }}<br><b>已发布批次</b>：{{ d.published_batches }}</div></el-col>
      <el-col :span="9"><div ref="riskChart" style="height:220px;"></div></div>
      <el-col :span="9"><div ref="stateChart" style="height:220px;"></div></div>
    </el-row>
  </el-card>
  <el-card v-else shadow="never"><el-empty description="当前角色无看板权限"/></el-card>`,
  data: () => ({ d: {} }),
  async mounted() {
    this.d = await API.get('/api/dashboard');
    const risk = this.$refs.riskChart, state = this.$refs.stateChart;
    const mk = (el, title, data) => {
      const ch = echarts.init(el);
      ch.setOption({ title: { text: title, left: 'center', textStyle: { fontSize: 13 } },
        tooltip: { trigger: 'item' },
        series: [{ type: 'pie', radius: ['38%', '65%'],
                   data: Object.entries(data).map(([k, v]) => ({ name: k, value: v })),
                   label: { fontSize: 11 } }] });
    };
    mk(risk, '风险分布（当前口径）', this.d.risk_distribution || {});
    mk(state, '工作流状态分布', this.d.state_distribution || {});
  },
};

/* —— 通话列表 + 详情（证据链 + 对话轮次高亮）—— */
const CallsView = {
  template: `
  <el-card shadow="never">
    <template #header><b>☎ 通话列表</b>
      <el-select v-model="risk" size="small" clearable placeholder="风险等级" style="margin-left:16px; width:130px;">
        <el-option v-for="(v, k) in RISK_LABEL" :key="k" :value="k" :label="v[0]"/></el-select>
      <el-button size="small" style="margin-left:8px;" @click="load">刷新</el-button>
      <el-tag v-if="isOperator" size="small" type="info" style="margin-left:8px;">个人视图：仅显示本人通话</el-tag>
    </template>
    <el-table :data="rows" size="small" border @row-click="openDetail" style="cursor:pointer;">
      <el-table-column prop="call_id" label="call_id" min-width="150" class-name="mono"/>
      <el-table-column prop="agent_id" label="坐席" width="100"/>
      <el-table-column label="风险" width="90">
        <template #default="{row}">
          <el-tag :type="riskTag(row.call_risk_level ?? row.risk_level).type" size="small">{{ riskTag(row.call_risk_level ?? row.risk_level).label }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="必审" width="70"><template #default="{row}"><el-tag v-if="row.must_review" type="danger" size="small">必审</el-tag></template></el-table-column>
      <el-table-column label="抽检" width="70"><template #default="{row}"><el-tag v-if="row.sampled_review" type="warning" size="small">抽检</el-tag></template></el-table-column>
      <el-table-column label="状态" width="110">
        <template #default="{row}">{{ STATE_LABEL[row.state] || row.state }}</template>
      </el-table-column>
      <el-table-column prop="archive_status" label="归档态" width="190"/>
    </el-table>

    <el-drawer v-model="detail.open" :title="'通话详情 ' + detail.id" size="62%">
      <template v-if="detail.data">
        <el-descriptions :column="3" size="small" border>
          <el-descriptions-item label="风险等级">
            <el-tag :type="riskTag(detail.data.report.call_risk_level).type" size="small">{{ riskTag(detail.data.report.call_risk_level).label }}</el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="结论版本">v{{ detail.data.report.call_conclusion_version }}</el-descriptions-item>
          <el-descriptions-item label="归档态">{{ detail.data.report.archive_status }}</el-descriptions-item>
        </el-descriptions>

        <div class="seg-title">命中明细（证据链 · 候选全列）</div>
        <el-table :data="detail.data.report.findings" size="small" border>
          <el-table-column prop="rule_id" label="规则" width="90"/>
          <el-table-column prop="rule_name" label="业务名称" min-width="170"/>
          <el-table-column label="等级" width="70"><template #default="{row}">{{ row.severity }}</template></el-table-column>
          <el-table-column label="最终命中" width="80">
            <template #default="{row}">
              <el-tag v-if="row.is_final_hit && !row.exemption_applied" type="danger" size="small">命中</el-tag>
              <el-tag v-else-if="row.exemption_applied" type="info" size="small">免责</el-tag>
              <el-tag v-else type="warning" size="small">候选</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="组号" width="140" prop="candidate_group_id"/>
          <el-table-column label="证据（命中轮次）" min-width="260">
            <template #default="{row}">
              <div class="evidence">turn#{{ row.matched_turn_id }}：{{ row.evidence_quote }}</div>
              <div v-if="row.candidate_reason" style="font-size:12px; color:#909399;">{{ row.candidate_reason }}</div>
            </template>
          </el-table-column>
        </el-table>

        <div class="seg-title">对话原文（命中轮次红色高亮）</div>
        <div v-for="t in detail.data.dialogue" :key="t.turn_id"
             :class="['turn', { 'turn-hit': hitTurns.has(String(t.turn_id)) }]"
             style="padding:3px 8px; font-size:13px;">
          <span :class="t.speaker==='agent' ? 'turn-agent' : 'turn-customer'">{{ t.speaker==='agent' ? '坐席' : '客户' }}</span>
          <span style="color:#909399;">#{{ t.turn_id }}</span> {{ t.text }}
        </div>
      </template>
    </el-drawer>
  </el-card>`,
  data: () => ({ rows: [], risk: '', detail: { open: false, id: '', data: null } }),
  computed: {
    isOperator: () => API.user && API.user.role === 'operator',
    hitTurns() {
      const s = new Set();
      (this.detail.data?.report?.findings || []).forEach(f => {
        if (f.is_final_hit && f.matched_turn_id != null) s.add(String(f.matched_turn_id));
      });
      return s;
    },
  },
  watch: { risk: 'load' },
  async mounted() { this.load(); },
  methods: {
    async load() {
      const q = this.risk ? `?risk=${this.risk}` : '';
      this.rows = await API.get('/api/calls' + q);
    },
    riskTag(k) { const v = RISK_LABEL[k] || [k, 'info']; return { label: v[0], type: v[1] }; },
    async openDetail(row) {
      this.detail.id = row.call_id; this.detail.open = true; this.detail.data = null;
      this.detail.data = await API.get('/api/calls/' + row.call_id);
    },
  },
};

/* —— 复核工作台（节点④ HITL 回填）—— */
const ReviewView = {
  template: `
  <el-card shadow="never">
    <template #header><b>🧑‍⚖️ 复核工作台（节点④ 录音级复核）</b>
      <el-button size="small" style="margin-left:8px;" @click="load">刷新待办</el-button>
    </template>
    <el-empty v-if="!items.length" description="暂无待复核通话（must_review / 抽检命中 / 等待终审）"/>
    <el-collapse v-else v-model="active">
      <el-collapse-item v-for="it in items" :key="it.call_id" :name="it.call_id">
        <template #title>
          <b class="mono">{{ it.call_id }}</b>
          <el-tag :type="riskTag(it.call_risk_level).type" size="small" style="margin:0 8px;">{{ riskTag(it.call_risk_level).label }}</el-tag>
          <el-tag v-if="it.task_type_pending" type="warning" size="small">等待终审（task_type 空值）</el-tag>
          <el-tag v-if="it.invalid_sample" type="info" size="small">无效样本</el-tag>
        </template>
        <el-table :data="it.findings" size="small" border>
          <el-table-column prop="seq" label="seq" width="55"/>
          <el-table-column prop="rule_id" label="规则" width="90"/>
          <el-table-column prop="severity" label="等级" width="70"/>
          <el-table-column label="候选" width="70"><template #default="{row}"><el-tag v-if="row.is_candidate" type="warning" size="small">候选</el-tag></template></el-table-column>
          <el-table-column label="命中" width="70"><template #default="{row}"><el-tag v-if="row.is_final_hit" type="danger" size="small">命中</el-tag></template></el-table-column>
          <el-table-column label="证据" min-width="300">
            <template #default="{row}"><div class="evidence">turn#{{ row.matched_turn_id }}：{{ row.evidence_quote }}</div>
            <div v-if="row.candidate_reason" style="font-size:12px;color:#909399;">{{ row.candidate_reason }}</div></template>
          </el-table-column>
        </el-table>

        <el-divider>复核回填（review_id 幂等，重复提交不重复落库）</el-divider>
        <el-form label-width="110px" size="small" style="max-width:760px;">
          <el-form-item label="候选择一">
            <el-select v-model="form[it.call_id].candidate_adopt_seq" clearable placeholder="采纳为最终命中的候选 seq（可空）" style="width:280px;">
              <el-option v-for="f in candidates(it)" :key="f.seq" :value="f.seq"
                         :label="'seq ' + f.seq + ' · ' + f.rule_id"/>
            </el-select>
          </el-form-item>
          <el-form-item label="误报放行">
            <el-select v-model="form[it.call_id].misreport_release" multiple placeholder="放行的命中条 seq（多选）" style="width:280px;">
              <el-option v-for="f in it.findings" :key="f.seq" :value="f.seq" :label="'seq ' + f.seq + ' · ' + f.rule_id"/>
            </el-select>
          </el-form-item>
          <el-form-item label="人工定级">
            <el-radio-group v-model="form[it.call_id].grading">
              <el-radio-button value="qualified">合格</el-radio-button>
              <el-radio-button value="medium">一般</el-radio-button>
              <el-radio-button value="high">严重</el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item label="复核意见"><el-input v-model="form[it.call_id].comment" type="textarea" :rows="2" placeholder="复核意见（必填）"/></el-form-item>
          <el-button type="primary" size="small" :loading="form[it.call_id].busy"
                     @click="submit(it)">提交复核结论</el-button>
        </el-form>
      </el-collapse-item>
    </el-collapse>
  </el-card>`,
  data: () => ({ items: [], active: [], form: {} }),
  async mounted() { this.load(); },
  methods: {
    async load() {
      this.items = await API.get('/api/reviews/todo');
      this.items.forEach(it => {
        if (!this.form[it.call_id]) this.form[it.call_id] = {
          candidate_adopt_seq: null, misreport_release: [], grading: '', comment: '', busy: false };
      });
    },
    riskTag(k) { const v = RISK_LABEL[k] || [k, 'info']; return { label: v[0], type: v[1] }; },
    candidates(it) { return it.findings.filter(f => f.is_candidate); },
    async submit(it) {
      const f = this.form[it.call_id];
      if (!f.comment) { ElMessage.warning('请填写复核意见'); return; }
      f.busy = true;
      try {
        await API.post('/api/reviews/submit', {
          call_id: it.call_id,
          review_id: 'REV-' + it.call_id + '-' + Date.now(),
          reviewer: API.user.username,
          decision: 'confirm',
          candidate_adopt_seq: f.candidate_adopt_seq,
          misreport_release: f.misreport_release,
          grading: f.grading || null,
          comment: f.comment,
        });
        ElMessage.success('复核结论已回填，图已恢复（通话进入等待 15:00 报告生成）');
        this.load();
      } catch (e) { ElMessage.error(String(e.message || e)); }
      f.busy = false;
    },
  },
};

/* —— 日批发布件（节点⑥ 审核 + 主管发布）—— */
const ReportsView = {
  template: `
  <el-card shadow="never">
    <template #header><b>📦 日批发布件（节点⑤ 三段式装配 + 节点⑥ 发布审核）</b>
      <el-select v-model="status" size="small" clearable placeholder="批次状态" style="margin-left:16px; width:160px;">
        <el-option v-for="s in ['draft','in_review','ready_to_publish','published']" :key="s" :value="s" :label="s"/>
      </el-select>
      <el-button size="small" style="margin-left:8px;" @click="load">刷新</el-button>
      <el-tag v-if="canReview" type="warning" size="small" style="margin-left:8px;">发布审核权限</el-tag>
    </template>
    <el-table :data="rows" size="small" border>
      <el-table-column prop="publish_batch_id" label="批次号" min-width="190" class-name="mono"/>
      <el-table-column prop="publish_date" label="发布日" width="110"/>
      <el-table-column label="状态" width="130">
        <template #default="{row}"><el-tag :type="statusTag(row.report_status)" size="small">{{ row.report_status }}</el-tag></template>
      </el-table-column>
      <el-table-column label="更正件" width="80"><template #default="{row}"><el-tag v-if="row.is_correction" type="danger" size="small">CORR</el-tag></template></el-table-column>
      <el-table-column label="统计" min-width="240">
        <template #default="{row}">
          总 {{ row.aggregated_summary?.total_calls ?? '-' }} · 必审 {{ row.aggregated_summary?.must_review_count ?? '-' }} ·
          高 {{ row.aggregated_summary?.risk_distribution?.high ?? 0 }} / 中 {{ row.aggregated_summary?.risk_distribution?.medium ?? 0 }} /
          合格 {{ row.aggregated_summary?.risk_distribution?.qualified ?? 0 }}
        </template>
      </el-table-column>
      <el-table-column label="操作" width="240">
        <template #default="{row}">
          <el-button size="small" @click="detail=row">查看</el-button>
          <template v-if="canReview && row.report_status==='in_review'">
            <el-button size="small" type="success" @click="review(row, 'approve')">通过</el-button>
            <el-button size="small" type="danger" @click="review(row, 'reject')">驳回</el-button>
          </template>
          <el-button v-if="canReview && row.report_status==='ready_to_publish'" size="small" type="warning"
                     @click="publish(row)">手动发布</el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-drawer v-model="detailOpen" :title="'发布件 ' + (detail && detail.publish_batch_id)" size="60%">
      <template v-if="detail">
        <div class="seg-title">① 已复核录音段（reviewed_audio_summary）</div>
        <div class="kv">共 {{ detail.reviewed_audio_summary?.count ?? 0 }} 通</div>
        <div class="seg-title">② 自动合格段（auto_passed_summary）</div>
        <div class="kv">共 {{ detail.auto_passed_summary?.count ?? 0 }} 通</div>
        <div class="seg-title">③ 聚合统计段（aggregated_summary）</div>
        <pre style="background:#f5f7fa; padding:10px; font-size:12px; overflow:auto;">{{ JSON.stringify(detail.aggregated_summary, null, 2) }}</pre>
        <div class="seg-title">④ 双受众 · 业务员版（operator_report，个人视图已过滤）</div>
        <pre style="background:#f0f9eb; padding:10px; font-size:12px; overflow:auto;">{{ JSON.stringify(detail.operator_report, null, 2) }}</pre>
        <div class="seg-title">⑤ 双受众 · 质检版（qc_highrisk_report）</div>
        <pre style="background:#fdf6ec; padding:10px; font-size:12px; overflow:auto;">{{ JSON.stringify(detail.qc_highrisk_report, null, 2) }}</pre>
      </template>
    </el-drawer>
  </el-card>`,
  data: () => ({ rows: [], status: '', detail: null, detailOpen: false }),
  computed: {
    canReview: () => ['qc_lead', 'admin'].includes(API.user.role),
  },
  watch: { status: 'load' },
  async mounted() { this.load(); },
  methods: {
    async load() {
      const q = this.status ? `?status=${this.status}` : '';
      this.rows = await API.get('/api/reports' + q);
    },
    statusTag(s) {
      return { draft: 'info', in_review: 'primary', ready_to_publish: 'warning',
               published: 'success' }[s] || 'info';
    },
    async review(row, decision) {
      try {
        if (decision === 'reject') {
          const { value } = await ElMessageBox.prompt(
            '驳回必须填写「问题点标记 + 复核意见」（技术 Spec §5.2）', '驳回发布件', {
              inputPlaceholder: '问题点标记 + 复核意见（必填）',
              inputValidator: v => !!v || '驳回意见必填',
            });
          await API.post('/api/reports/review', {
            publish_batch_id: row.publish_batch_id,
            review_id: 'REV-B-' + row.publish_batch_id + '-' + Date.now(),
            reviewer: API.user.username, decision,
            issue_marks: [value], comment: value,
          });
        } else {
          await API.post('/api/reports/review', {
            publish_batch_id: row.publish_batch_id,
            review_id: 'REV-B-' + row.publish_batch_id + '-' + Date.now(),
            reviewer: API.user.username, decision, comment: '批次确认',
          });
        }
        ElMessage.success(decision === 'approve' ? '已通过 → ready_to_publish 缓冲区' : '已驳回 → 回退 draft 重装配');
        this.load();
      } catch (e) { if (e !== 'cancel') ElMessage.error(String(e.message || e)); }
    },
    async publish(row) {
      try {
        await ElMessageBox.confirm(
          `手动发布 ${row.publish_batch_id}（与 17:00 自动发布共用批次号序列；force 越过工作日历）`,
          '主管手动发布', { type: 'warning' });
        const out = await API.post('/api/publish/' + row.publish_batch_id, {});
        ElMessage.success('已发布：' + out.publish_batch_id +
                          (out.switched_calls?.length ? '；is_current 已切换：' + out.switched_calls : ''));
        this.load();
      } catch (e) { if (e !== 'cancel') ElMessage.error(String(e.message || e)); }
    },
  },
};

/* —— 申诉页（两层版本）—— */
const AppealsView = {
  template: `
  <el-card shadow="never">
    <template #header><b>⚖️ 申诉（两层版本：发起不动版本 · 改判才递增 · 发布后才切 is_current）</b>
      <el-button size="small" style="margin-left:8px;" @click="load">刷新</el-button>
    </template>
    <el-form v-if="isOperator" inline size="small" style="margin-bottom:12px;">
      <el-form-item label="call_id"><el-input v-model="newForm.call_id" style="width:180px;"/></el-form-item>
      <el-form-item label="申诉理由"><el-input v-model="newForm.reason" style="width:280px;"/></el-form-item>
      <el-button type="primary" size="small" @click="create">发起申诉</el-button>
    </el-form>
    <el-table :data="rows" size="small" border>
      <el-table-column prop="appeal_id" label="申诉号" min-width="200" class-name="mono"/>
      <el-table-column prop="call_id" label="通话" width="150" class-name="mono"/>
      <el-table-column prop="appealer" label="申诉人" width="110"/>
      <el-table-column label="状态" width="130">
        <template #default="{row}"><el-tag :type="row.appeal_status==='appeal_pending' ? 'warning' : 'success'" size="small">{{ row.appeal_status }}</el-tag></template>
      </el-table-column>
      <el-table-column prop="final_decision" label="终审" width="90"/>
      <el-table-column prop="reason" label="理由" min-width="180"/>
      <el-table-column label="操作" width="240">
        <template #default="{row}">
          <template v-if="canResolve && row.appeal_status==='appeal_pending'">
            <el-button size="small" type="danger" @click="resolve(row, 'overturn')">改判</el-button>
            <el-button size="small" @click="resolve(row, 'maintain')">维持</el-button>
          </template>
        </template>
      </el-table-column>
    </el-table>
  </el-card>`,
  data: () => ({ rows: [], newForm: { call_id: '', reason: '' } }),
  computed: {
    isOperator: () => API.user.role === 'operator',
    canResolve: () => ['qc_lead', 'admin'].includes(API.user.role),
  },
  async mounted() { this.load(); },
  methods: {
    async load() { this.rows = await API.get('/api/appeals'); },
    async create() {
      if (!this.newForm.call_id) { ElMessage.warning('call_id 必填'); return; }
      try {
        const out = await API.post('/api/appeals', this.newForm);
        ElMessage.success('申诉已登记（appeal_pending，版本与 is_current 不动）');
        this.load();
      } catch (e) { ElMessage.error(String(e.message || e)); }
    },
    async resolve(row, decision) {
      try {
        if (decision === 'maintain') {
          const { value } = await ElMessageBox.prompt('终审意见', '维持原判（直接归档）', {
            inputValidator: v => !!v || '意见必填' });
          await API.post(`/api/appeals/${row.appeal_id}/resolve`, {
            decision, reviewer: API.user.username, comment: value });
          ElMessage.success('维持原判，已归档');
        } else {
          const { value } = await ElMessageBox.prompt(
            '改判指令：放行 seq 列表（逗号分隔，可空）', '终审改判（派生 v+1 + 更正发布件）', {
              inputPlaceholder: '如：1,2'});
          const release = value.split(',').map(s => s.trim()).filter(Boolean).map(Number);
          await API.post(`/api/appeals/${row.appeal_id}/resolve`, {
            decision: 'overturn', reviewer: API.user.username,
            review_id: 'REV-C-' + row.appeal_id + '-' + Date.now(),
            comment: '终审改判', misreport_release: release,
            final_grading: release.length ? 'qualified' : 'medium' });
          ElMessage.success('改判已生效：v+1 已派生，更正发布件进入节点⑥（请在日批页审核并发布）');
        }
        this.load();
      } catch (e) { if (e !== 'cancel') ElMessage.error(String(e.message || e)); }
    },
  },
};

/* —— 规则速查 —— */
const RulesView = {
  template: `
  <el-card shadow="never">
    <template #header><b>📖 规则速查（12 条判定规则 · 业务口径）</b></template>
    <el-table :data="rules" size="small" border>
      <el-table-column prop="rule_id" label="编号" width="90" class-name="mono"/>
      <el-table-column prop="name" label="业务名称" min-width="200"/>
      <el-table-column label="等级" width="70"><template #default="{row}"><el-tag :type="row.severity==='severe' ? 'danger' : 'warning'" size="small">{{ row.severity==='severe' ? '严重' : '一般' }}</el-tag></template></el-table-column>
      <el-table-column prop="channel" label="判定通道" width="110"/>
      <el-table-column prop="criteria" label="判定标准" min-width="380"/>
    </el-table>
  </el-card>`,
  data: () => ({ rules: [] }),
  async mounted() { this.rules = await API.get('/api/rules'); },
};

/* ==================== 应用装配 ==================== */
const app = createApp({
  setup() {
    const view = ref('calls');
    // 响应式登录态（API.token/API.user 是普通对象属性，computed 不会追踪，须用 ref 携带）
    const logged = ref(!!API.token);
    const userState = ref(API.user);
    const loginForm = reactive({ username: '', password: '', busy: false });
    const roleMeta = computed(() => ROLE_META[userState.value?.role] || { label: '-', type: 'info' });
    const canDash = computed(() =>
      ['qc', 'qc_lead', 'compliance', 'admin'].includes(userState.value?.role));
    const menus = computed(() => {
      const r = userState.value?.role, m = [];
      if (canDash.value) m.push({ key: 'dashboard', title: '看板' });
      m.push({ key: 'calls', title: '通话' });
      if (['qc', 'qc_lead', 'admin'].includes(r)) m.push({ key: 'review', title: '复核工作台' });
      m.push({ key: 'reports', title: '日批发布件' });
      if (r !== 'compliance') m.push({ key: 'appeals', title: '申诉' });
      m.push({ key: 'rules', title: '规则速查' });
      return m;
    });
    async function doLogin() {
      loginForm.busy = true;
      try {
        const out = await API.login(loginForm.username, loginForm.password);
        API.token = out.access_token;
        API.user = out;
        localStorage.setItem('qc_token', out.access_token);
        localStorage.setItem('qc_user', JSON.stringify(out));
        logged.value = true;          // 响应式切换 → 登录框消失、进入工作台
        userState.value = out;
        view.value = 'calls';
        ElMessage.success('欢迎，' + out.display_name);
      } catch (e) { ElMessage.error(String(e.message || e)); }
      loginForm.busy = false;
    }
    function doLogout() {
      API.logout();
      logged.value = false;
      userState.value = null;
    }
    return { API, view, logged, loginForm, roleMeta, canDash, menus, doLogin, doLogout,
             RISK_LABEL, STATE_LABEL };
  },
  template: APP_TMPL,
});

app.use(ElementPlus, { locale: ElementPlusLocaleZhCn });  // 本地 vendor：全局对象即 locale
// 模块级常量挂到全局属性：运行时编译的子组件模板（STATE_LABEL/RISK_LABEL/API 引用）才能解析
app.config.globalProperties.RISK_LABEL = RISK_LABEL;
app.config.globalProperties.STATE_LABEL = STATE_LABEL;
app.config.globalProperties.API = API;
app.component('dashboard-view', DashboardView);
app.component('calls-view', CallsView);
app.component('review-view', ReviewView);
app.component('reports-view', ReportsView);
app.component('appeals-view', AppealsView);
app.component('rules-view', RulesView);
app.mount('#app');
