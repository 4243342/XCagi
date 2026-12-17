<template>
  <div class="persy-brain page-view active">
    <header class="brain-toolbar" :class="{ 'brain-toolbar--user-memory': personalMemoryOpen }">
      <div class="brain-identity">
        <span class="brain-identity__mark" aria-hidden="true">
          <span></span>
        </span>
        <div>
          <div class="brain-kicker">
            {{ adminOmniscient ? 'Omniscient Console' : 'Persy Cognitive Map' }}
          </div>
          <strong>{{ adminOmniscient ? '全知知识网络' : '企业知识网络' }}</strong>
        </div>
      </div>

      <div v-if="!personalMemoryOpen" class="view-switch" role="tablist" aria-label="知识视图">
        <button
          v-for="item in viewModes"
          :key="item.value"
          type="button"
          role="tab"
          :aria-selected="viewMode === item.value"
          :class="{ active: viewMode === item.value }"
          @click="viewMode = item.value"
        >
          <i :class="`fa ${item.icon}`" aria-hidden="true"></i>
          <span>{{ item.label }}</span>
        </button>
      </div>

      <div class="toolbar-actions">
        <label class="dataset-switch" title="知识空间">
          <span>空间</span>
          <select v-model="selectedSpace">
            <option v-for="item in datasetOptions" :key="item.id" :value="item.id">
              {{ item.label }}
            </option>
            <option :value="userMemorySpaceId">用户记忆</option>
          </select>
        </label>
        <template v-if="!personalMemoryOpen">
          <button
            type="button"
            class="icon-button"
            title="导出知识空间"
            aria-label="导出知识空间"
            @click="exportDatasetJson"
          >
            <i class="fa fa-download" aria-hidden="true"></i>
          </button>
          <button
            type="button"
            class="icon-button"
            title="导入知识空间"
            aria-label="导入知识空间"
            @click="pickImportFile"
          >
            <i class="fa fa-upload" aria-hidden="true"></i>
          </button>
          <input
            ref="importInput"
            type="file"
            accept=".json,application/json"
            hidden
            @change="importDatasetFile"
          />
          <span v-if="transferMessage" class="transfer-status" role="status">{{ transferMessage }}</span>
          <button
            v-if="adminOmniscient"
            type="button"
            class="icon-button"
            title="重建索引"
            aria-label="重建索引"
            :disabled="rebuildingIndex"
            @click="rebuildActiveIndex"
          >
            <i class="fa fa-database" :class="{ spinning: rebuildingIndex }" aria-hidden="true"></i>
          </button>
          <span class="retrieval-state" :class="{ semantic: semanticAvailable }">
            <span class="retrieval-state__dot" aria-hidden="true"></span>
            {{ retrievalModeText }}
          </span>
          <button
            v-if="viewMode === 'graph'"
            type="button"
            class="icon-button"
            title="复位图谱"
            aria-label="复位图谱"
            @click="resetGraphView"
          >
            <i class="fa fa-crosshairs" aria-hidden="true"></i>
          </button>
          <button
            type="button"
            class="icon-button"
            title="刷新知识网络"
            aria-label="刷新知识网络"
            :disabled="loadingStatus || loadingGraph"
            @click="refreshAll"
          >
            <i class="fa fa-refresh" :class="{ spinning: loadingStatus || loadingGraph }" aria-hidden="true"></i>
          </button>
          <button v-if="pendingMemoryCount" type="button" class="memory-review-button" title="审核待确认记忆" @click="openPendingMemories">
            <i class="fa fa-check-square-o" aria-hidden="true"></i>
            <span>{{ pendingMemoryCount }} 待确认</span>
          </button>
          <button type="button" class="import-button" aria-label="导入知识" title="导入知识" @click="openImport('file')">
            <i class="fa fa-plus" aria-hidden="true"></i>
            <span>导入</span>
          </button>
        </template>
      </div>
    </header>

    <section v-if="!personalMemoryOpen && adminOmniscient && omniscient" class="omniscient-strip" aria-label="全知总览">
      <div>
        <strong>{{ omniscient.document_count || 0 }}</strong>
        <span>全库文档</span>
      </div>
      <div>
        <strong>{{ omniscient.chunk_count || 0 }}</strong>
        <span>切片</span>
      </div>
      <div>
        <strong>{{ omniscient.dataset_count || 0 }}</strong>
        <span>知识空间</span>
      </div>
      <div>
        <strong>{{ semanticAvailable ? '语义' : (Number(omniscient.document_count || 0) > 0 ? '未建索引' : '未就绪') }}</strong>
        <span>召回</span>
      </div>
      <p v-if="omniscientHint" class="omniscient-strip__hint">{{ omniscientHint }}</p>
    </section>

    <main v-if="personalMemoryOpen" class="brain-stage brain-stage--user-memory">
      <PersyUserMemory />
    </main>
    <div v-else class="brain-workspace">
      <main class="brain-stage" @dragover.prevent @drop.prevent="dropKnowledgeFile">
        <div class="brain-stage__body">
        <template v-if="viewMode === 'graph'">
          <PersyKnowledgeGraph
            ref="graphComponent"
            :graph="graph"
            :selected-node-id="selectedNode?.id || ''"
            :recall="recallState"
            :loading="loadingGraph"
            @select-node="selectNode"
            @onboarding-action="handleOnboardingAction"
          />

          <div v-if="knowledgeEmpty" class="graph-empty-actions">
            <button type="button" class="import-button" @click="openImport('file')">导入资料</button>
            <button type="button" class="secondary-button" @click="openImport('text')">粘贴文本</button>
          </div>

          <div class="graph-hud graph-hud--stats" aria-label="图谱状态">
            <div>
              <strong>{{ graphNodeCount }}</strong>
              <span>内容</span>
            </div>
            <div>
              <strong>{{ graphEdgeCount }}</strong>
              <span>关系</span>
            </div>
            <div>
              <strong>{{ documentCount }}</strong>
              <span>来源</span>
            </div>
          </div>

          <div class="graph-legend" aria-label="节点图例">
            <span v-for="item in legendItems" :key="item.type">
              <i :style="{ background: item.color }" aria-hidden="true"></i>
              {{ item.label }}
            </span>
          </div>
        </template>

        <PersyNodeCards
          v-else-if="viewMode === 'cards'"
          v-model:filter="nodeFilter"
          :nodes="filteredNodes"
          :selected-node-id="selectedNode?.id || ''"
          @select="selectNode"
          @import="openImport('file')"
        />

        <PersyMemoryList
          v-else-if="viewMode === 'memories'"
          :dataset-id="activeDatasetId"
          :memories="orderedMemories"
          :loading="loadingMemories"
          :active-count="activeMemoryCount"
          :pending-count="pendingMemoryCount"
          :selected-memory-id="selectedMemory?.memory_id || ''"
          :mutating="mutatingMemory"
          @select="selectMemory"
          @confirm="confirmMemory"
          @reject="rejectMemory"
        />

        <PersySourceList
          v-else
          :documents="documents"
          :directory="sourceDirectory"
          :query="sourceQuery"
          :tag="sourceTag"
          :loading="loadingSources"
          :error="sourceError"
          @filter="filterSources"
          @page="pageSources"
          @retry="refreshSources"
          :deleting-document-id="deletingDocumentId"
          @select="openDocument"
          @delete="deleteDocument"
          @import="openImport('file')"
        />

        </div>

        <form class="ask-dock" role="search" :aria-busy="querying" @submit.prevent="queryKnowledge">
          <span class="ask-dock__icon" aria-hidden="true">
            <i class="fa fa-bolt"></i>
          </span>
          <input
            ref="queryInput"
            v-model="queryText"
            type="text"
            autocomplete="off"
            :placeholder="knowledgeQueryPlaceholder"
            aria-label="向 Persy 提问"
          />
          <button type="submit" :disabled="querying" aria-label="发送问题" title="发送问题">
            <i :class="querying ? 'fa fa-circle-o-notch fa-spin' : 'fa fa-arrow-right'" aria-hidden="true"></i>
          </button>
          <div class="ask-dock__options" aria-label="检索设置">
            <label>
              <span>模式</span>
              <select v-model="retrievalMode" aria-label="检索模式">
                <option value="hybrid">混合</option>
                <option value="vector">语义</option>
                <option value="keyword">关键词</option>
              </select>
            </label>
            <label class="ask-dock__toggle">
              <input v-model="expandSection" type="checkbox" />
              <span>整章扩展</span>
            </label>
            <label v-if="datasetOptions.length > 1" class="ask-dock__toggle">
              <input v-model="crossDataset" type="checkbox" />
              <span>跨库</span>
            </label>
            <label>
              <span>多样性</span>
              <select v-model.number="mmrLambda" aria-label="MMR 多样性">
                <option :value="0">关</option>
                <option :value="0.5">中</option>
                <option :value="0.7">强</option>
              </select>
            </label>
            <button type="button" class="ask-dock__term" @click="toggleSynonymEditor">术语</button>
            <button type="button" class="ask-dock__term" @click="toggleQaPairs">问答</button>
            <button type="button" class="ask-dock__term" @click="toggleApiKeys">分享</button>
          </div>
          <div v-if="apiKeysOpen" class="ask-dock__synonyms" aria-label="外部 API 密钥">
            <div class="api-key-row">
              <input v-model="apiKeyLabel" placeholder="用途（可选）" aria-label="密钥用途" />
              <button type="button" :disabled="apiKeyBusy" @click="createApiKey">
                生成只读密钥
              </button>
            </div>
            <p v-if="newApiKey" class="api-key-new">
              只显示一次：<code>{{ newApiKey }}</code>
            </p>
            <ul v-if="apiKeyItems.length" class="api-key-list">
              <li v-for="item in apiKeyItems" :key="item.token_id">
                <span>{{ item.label || '未命名' }} · {{ item.prefix }}…</span>
                <button
                  type="button"
                  :disabled="apiKeyBusy || Boolean(item.revoked_at)"
                  @click="revokeApiKey(item.token_id)"
                >
                  {{ item.revoked_at ? '已回收' : '回收' }}
                </button>
              </li>
            </ul>
            <span v-if="apiKeyMessage" role="status">{{ apiKeyMessage }}</span>
          </div>
          <div v-if="synonymEditorOpen" class="ask-dock__synonyms" aria-label="术语表">
            <textarea
              v-model="synonymDraft"
              rows="3"
              placeholder="每行一组：退款=退货,退钱"
              aria-label="术语表"
            ></textarea>
            <div class="ask-dock__synonym-actions">
              <button type="button" :disabled="synonymSaving" @click="saveSynonyms">
                {{ synonymSaving ? '保存中…' : '保存术语' }}
              </button>
              <span v-if="synonymMessage" role="status">{{ synonymMessage }}</span>
            </div>
          </div>
          <div v-if="qaPairsOpen" class="ask-dock__synonyms" aria-label="问答对">
            <textarea
              v-model="qaPairsDraft"
              rows="4"
              placeholder="JSON 问答数组（[] 清空）；也支持无歧义的两列 CSV/TSV"
              aria-label="问答对"
            ></textarea>
            <div class="ask-dock__synonym-actions">
              <button type="button" :disabled="qaPairsSaving" @click="saveQaPairs">
                {{ qaPairsSaving ? '保存中…' : '保存问答对' }}
              </button>
              <span v-if="qaPairsMessage" role="status">{{ qaPairsMessage }}</span>
            </div>
            <ul v-if="qaPairItems.length" class="qa-pair-list">
              <li v-for="item in qaPairItems" :key="item.qa_id || item.question">
                <strong>{{ item.question }}</strong>
                <span>{{ item.answer }}</span>
              </li>
            </ul>
          </div>
          <p v-if="querying" class="ask-dock__status" role="status">正在检索知识，请稍候…</p>
          <p v-else-if="queryError" class="ask-dock__error" role="alert">{{ queryError }}</p>
        </form>
      </main>

      <aside class="brain-inspector" :class="{ 'is-open': mobileInspectorOpen }">
        <header class="inspector-header">
          <div class="inspector-tabs" role="tablist" aria-label="详情面板">
            <button
              type="button"
              role="tab"
              :aria-selected="inspectorTab === 'node'"
              :class="{ active: inspectorTab === 'node' }"
              @click="inspectorTab = 'node'"
            >
              节点
            </button>
            <button
              type="button"
              role="tab"
              :aria-selected="inspectorTab === 'recall'"
              :class="{ active: inspectorTab === 'recall' }"
              @click="inspectorTab = 'recall'"
            >
              召回 <span v-if="resultChunks.length">{{ resultChunks.length }}</span>
            </button>
            <button
              type="button"
              role="tab"
              :aria-selected="inspectorTab === 'chunks'"
              :class="{ active: inspectorTab === 'chunks' }"
              :disabled="!chunkDocumentId"
              @click="inspectorTab = 'chunks'"
            >
              分块 <span v-if="chunkTotal">{{ chunkTotal }}</span>
            </button>
          </div>
          <button type="button" class="inspector-mobile-close" aria-label="关闭详情" title="关闭详情" @click="mobileInspectorOpen = false">
            <i class="fa fa-times" aria-hidden="true"></i>
          </button>
        </header>

        <div v-if="inspectorTab === 'node'" class="inspector-scroll">
          <template v-if="selectedNode">
            <div class="node-detail__heading">
              <span class="node-detail__icon" :class="`node-detail__icon--${selectedNode.type}`">
                <i :class="`fa ${nodeIcon(selectedNode.type)}`" aria-hidden="true"></i>
              </span>
              <div>
                <span>{{ nodeTypeLabel(selectedNode.type) }}</span>
                <h3>{{ selectedNode.label }}</h3>
              </div>
            </div>
            <p class="node-detail__summary">{{ selectedNode.summary || '暂无摘要' }}</p>

            <dl v-if="selectedNodeFacts.length" class="fact-list">
              <template v-for="row in selectedNodeFacts" :key="row.label">
                <dt>{{ row.label }}</dt>
                <dd>{{ row.value }}</dd>
              </template>
            </dl>

            <template v-if="selectedMemory">
              <form v-if="memoryEditing" class="memory-editor" @submit.prevent="saveMemoryEdit">
                <label>
                  <span>主体</span>
                  <input v-model.trim="memoryDraftSubject" type="text" maxlength="48" required />
                </label>
                <label>
                  <span>关系</span>
                  <input v-model.trim="memoryDraftPredicate" type="text" maxlength="32" required />
                </label>
                <label>
                  <span>内容</span>
                  <textarea v-model.trim="memoryDraftObject" rows="3" maxlength="160" required></textarea>
                </label>
                <label>
                  <span>主体类型</span>
                  <select v-model="memoryDraftSubjectType">
                    <option v-for="kind in memoryEntityTypes" :key="kind.value" :value="kind.value">{{ kind.label }}</option>
                  </select>
                </label>
                <label>
                  <span>对象类型</span>
                  <select v-model="memoryDraftObjectType">
                    <option v-for="kind in memoryEntityTypes" :key="kind.value" :value="kind.value">{{ kind.label }}</option>
                  </select>
                </label>
                <label>
                  <span>关系取值约束</span>
                  <select v-model="memoryDraftCardinality">
                    <option value="">未声明</option>
                    <option value="one">单值（冲突需审核）</option>
                    <option value="many">多值</option>
                  </select>
                </label>
                <label>
                  <span>业务生效时间（可选，含时区）</span>
                  <input v-model.trim="memoryDraftEffectiveFrom" type="text" maxlength="64" placeholder="2026-01-01T00:00:00+08:00" />
                </label>
                <label>
                  <span>业务失效时间（可选，不含该时刻）</span>
                  <input v-model.trim="memoryDraftEffectiveUntil" type="text" maxlength="64" placeholder="2027-01-01T00:00:00+08:00" />
                </label>
                <div class="memory-editor__actions">
                  <button type="button" class="secondary-button" @click="cancelMemoryEdit">取消</button>
                  <button type="submit" class="memory-primary-button" :disabled="mutatingMemory">
                    {{ mutatingMemory ? '保存中' : '保存纠正' }}
                  </button>
                </div>
              </form>
              <div v-else class="memory-detail-actions">
                <button
                  v-if="selectedMemory.status === 'pending'"
                  type="button"
                  class="memory-primary-button"
                  :disabled="mutatingMemory"
                  @click="confirmMemory(selectedMemory)"
                >
                  <i class="fa fa-check" aria-hidden="true"></i>
                  确认记忆
                </button>
                <button type="button" class="secondary-button" :disabled="mutatingMemory" @click="startMemoryEdit(selectedMemory)">
                  <i class="fa fa-pencil" aria-hidden="true"></i>
                  纠正
                </button>
                <button
                  v-if="selectedMemory.status === 'pending'"
                  type="button"
                  class="secondary-button"
                  :disabled="mutatingMemory"
                  @click="rejectMemory(selectedMemory)"
                >
                  忽略
                </button>
                <button
                  v-else
                  type="button"
                  class="memory-delete-button"
                  :disabled="mutatingMemory"
                  title="删除记忆"
                  @click="deleteMemory(selectedMemory)"
                >
                  <i class="fa fa-trash-o" aria-hidden="true"></i>
                  删除
                </button>
              </div>
              <p v-if="memoryMessage" class="memory-message" role="status">{{ memoryMessage }}</p>
            </template>

            <button v-if="selectedNode.type !== 'core'" type="button" class="node-question-button" @click="askAboutSelectedNode">
              <i class="fa fa-comment-o" aria-hidden="true"></i>
              围绕此节点提问
            </button>
          </template>
          <div v-else class="inspector-empty">
            <span class="persy-orbit" aria-hidden="true"><i></i></span>
            <strong>Persy</strong>
            <span>{{ documentCount }} 个来源 · {{ chunkCount }} 个知识切片</span>
          </div>
        </div>

        <div v-else-if="inspectorTab === 'recall'" class="inspector-scroll recall-panel">
          <template v-if="lastQuery">
            <span class="recall-panel__eyebrow">{{ lastQuery }}</span>
            <span
              v-if="answerGrounded !== null"
              class="recall-grounding"
              :class="{ 'is-weak': answerGrounded === false }"
              role="status"
            >
              {{ answerGrounded ? `证据 ${Math.round((grounding || 0) * 100)}%` : '未命中足够证据' }}
            </span>
            <template v-if="queryMessage">
              <p class="recall-empty" role="status">{{ knowledgeEmpty ? '当前知识空间暂无可检索资料。请先导入文档或文本，再发起查询。' : `${queryMessage}。本次仅检索已入库的资料与可用记忆，可调整关键词或补充资料。` }}</p>
              <button type="button" class="secondary-button" @click="openImport('file')">{{ knowledgeEmpty ? '导入第一份资料' : '补充知识资料' }}</button>
              <button type="button" class="secondary-button" @click="toggleQueryGaps">查看知识缺口</button>
              <div v-if="gapsOpen" class="gap-list" aria-label="知识缺口">
                <p v-if="gapsLoading" class="recall-empty" role="status">正在加载知识缺口…</p>
                <p v-else-if="!queryGapItems.length" class="recall-empty">暂无未命中问题</p>
                <ol v-else>
                  <li v-for="(gap, index) in queryGapItems" :key="`${index}-${gap.query}`">
                    <span>{{ gap.query }}</span>
                    <em>×{{ gap.count }}</em>
                  </li>
                </ol>
                <button
                  v-if="queryGapItems.length"
                  type="button"
                  class="gap-clear"
                  @click="clearQueryGaps"
                >
                  清空缺口
                </button>
              </div>
              <p v-if="gapMessage" role="status">{{ gapMessage }}</p>
            </template>
            <div v-else-if="answerText" class="recall-answer">
              <template v-if="answerSegments.length">
                <template v-for="(segment, index) in answerSegments" :key="index">{{ segment.text }}<button
                  v-if="segment.citation?.document_id && segment.citation.dataset_id"
                  type="button" class="evidence-open"
                  :aria-label="`查看引用 ${segment.citation.index} 的原文`"
                  @click="openCitedDocument(segment.citation)"
                >[{{ segment.citation.index }}]</button><span v-else-if="segment.citation">[{{ segment.citation.index }}]</span></template>
              </template>
              <template v-else>{{ answerText }}</template>
            </div>
            <div v-if="answerText && !queryMessage" class="recall-feedback" aria-label="答案反馈">
              <button
                type="button"
                :class="{ 'is-active': feedbackRating === 'up' }"
                :disabled="feedbackRating !== ''"
                @click="submitAnswerFeedback('up')"
              >
                有帮助
              </button>
              <button
                type="button"
                :class="{ 'is-active': feedbackRating === 'down' }"
                :disabled="feedbackRating !== ''"
                @click="submitAnswerFeedback('down')"
              >
                没帮助
              </button>
              <span v-if="feedbackMessage" role="status">{{ feedbackMessage }}</span>
            </div>

            <div v-if="resultChunks.length" class="evidence-list">
              <article v-for="(chunk, index) in resultChunks" :key="evidenceKey(chunk, index)">
                <header>
                  <span :class="{ memory: isMemoryChunk(chunk) }"> {{ isMemoryChunk(chunk) ? 'M' : 'K' }}{{ index + 1 }} </span>
                  <strong>{{ normalizeChunkSource(chunk) }}</strong>
                  <em>{{ formatScore(chunk.score) }}</em>
                  <button
                    v-if="!isMemoryChunk(chunk) && chunk.metadata?.document_id"
                    type="button"
                    class="evidence-open"
                    @click="openRecallChunk(chunk)"
                  >
                    原文
                  </button>
                </header>
                <p><template v-for="(segment, segmentIndex) in evidenceSegments(chunk)" :key="segmentIndex"><mark v-if="segment.match">{{ segment.text }}</mark><span v-else>{{ segment.text }}</span></template></p>
              </article>
            </div>
          </template>
          <div v-else class="inspector-empty">
            <i class="fa fa-bolt" aria-hidden="true"></i>
            <strong>尚无召回轨迹</strong>
            <span>等待第一次知识召回</span>
          </div>
        </div>

        <div v-else class="inspector-scroll chunk-panel">
          <template v-if="chunkDocumentId">
            <span class="recall-panel__eyebrow">{{ chunkDocumentLabel }} · {{ chunkTotal }} 块</span>
            <p v-if="chunkLoading" class="recall-empty" role="status">正在加载分块…</p>
            <p v-else-if="chunkError" class="recall-empty" role="alert">{{ chunkError }}</p>
            <ol v-else class="chunk-list">
              <li v-for="(chunk, index) in sourceChunks" :key="`${index}-${chunk.chunk_index}`">
                <header>
                  <span>#{{ chunk.chunk_index ?? index }}</span>
                  <em>{{ (chunk.text || '').length }} 字</em>
                  <span v-if="typeof chunk.enabled === 'boolean'">{{ chunk.enabled ? '参与召回' : '已停用' }}</span>
                  <button v-if="canManageChunks && chunk.chunk_key" type="button" class="evidence-open"
                    :disabled="chunkSaving" @click="toggleChunk(chunk)">{{ chunk.enabled ? '停用' : '恢复' }}</button>
                </header>
                <p>{{ chunk.text }}</p>
              </li>
            </ol>
            <p v-if="chunkMutationError" class="recall-empty" role="alert">{{ chunkMutationError }}</p>
            <button
              v-if="!chunkLoading && !chunkError && sourceChunks.length < chunkTotal"
              type="button"
              class="secondary-button"
              :disabled="chunkLoadingMore"
              @click="loadMoreChunks"
            >
              {{ chunkLoadingMore ? '加载中…' : '加载更多分块' }}
            </button>
          </template>
          <div v-else class="inspector-empty">
            <i class="fa fa-th-list" aria-hidden="true"></i>
            <strong>选择资料来源</strong>
            <span>在「资料」列表点选文档即可预览分块</span>
          </div>
        </div>
      </aside>
    </div>

    <p v-if="!personalMemoryOpen && pageError" class="page-alert" role="alert">{{ pageError }}</p>
    <p v-if="!personalMemoryOpen && ingestMessage" class="page-toast" role="status">{{ ingestMessage }}</p>

    <PersyImportDrawer
      v-if="!personalMemoryOpen"
      ref="importDrawer"
      v-model:dataset-id-input="datasetIdInput"
      :dataset-id="activeDatasetId"
      :source-placeholder="knowledgeSourcePlaceholder"
      :text-placeholder="knowledgeTextPlaceholder"
      @apply-dataset="applyDataset"
      @clear-message="ingestMessage = ''"
      @ingested="handleIngested"
    />
  </div>
</template>

<script setup lang="ts">
import type { KnowledgeBaseCitation } from '@/api/knowledgeBase'
import { computed, onActivated, onMounted, ref, watch } from 'vue'
import PersyKnowledgeGraph from '@/components/persy/PersyKnowledgeGraph.vue'
import PersyImportDrawer from '@/components/persy/PersyImportDrawer.vue'
import PersyMemoryList from '@/components/persy/PersyMemoryList.vue'
import PersyNodeCards from '@/components/persy/PersyNodeCards.vue'
import PersySourceList from '@/components/persy/PersySourceList.vue'
import PersyUserMemory from '@/components/persy/PersyUserMemory.vue'
import type { KnowledgeBaseDocument, KnowledgeGraphNode, PersyMemoryRecord } from '@/api/knowledgeBase'
import { knowledgeBaseApi } from '@/api/knowledgeBase'
import { usePersyKnowledgeData, type PersyKnowledgeViewMode } from '@/composables/usePersyKnowledgeData'
import { usePersyRecallQuery } from '@/composables/usePersyRecallQuery'
import { usePersyMemoryGovernance } from '@/composables/usePersyMemoryGovernance'
import { evidenceKey, evidenceSegments, formatScore, formatSynonyms, isMemoryChunk, nodeIcon, nodeTypeLabel, normalizeChunkSource, parseSynonyms } from '@/composables/persyKnowledgeFormatters'
import { usePersyKnowledgeUiState } from './persy-knowledge/usePersyKnowledgeUiState'
import { usePersyKnowledgeInspector } from './persy-knowledge/usePersyKnowledgeInspector'
import { usePersyKnowledgeInteractions } from './persy-knowledge/usePersyKnowledgeInteractions'
import { usePersySourceChunks } from './persy-knowledge/usePersySourceChunks'

const props = defineProps<{ space?: 'user-memory' }>()
const userMemorySpaceId = 'user-memory'
const ui = usePersyKnowledgeUiState()
const {
  viewMode, inspectorTab, mobileInspectorOpen, nodeFilter, ingestMessage, deletingDocumentId,
  graphComponent, queryInput, importDrawer,
  knowledgeQueryPlaceholder, knowledgeSourcePlaceholder, knowledgeTextPlaceholder,
  viewModes, legendItems,
} = ui

const data = usePersyKnowledgeData({ viewMode })
const {
  activeDatasetId, datasetIdInput, adminOmniscient, omniscient, rebuildingIndex, omniscientQueryEnabled,
  status, graph, memories, selectedNode, loadingStatus, loadingGraph, loadingMemories, pageError,
  datasetOptions, documentCount, chunkCount, documents, graphNodeCount, graphEdgeCount,
  semanticAvailable, retrievalModeText, knowledgeNodes, omniscientHint,
  refreshStatus, refreshGraph, refreshMemories, refreshAll, applyDataset: switchDataset, rebuildActiveIndex,
  sourceDirectory, sourceQuery, sourceTag, loadingSources, sourceError, refreshSources, filterSources, pageSources,
} = data
const personalMemoryOpen = ref(false)
watch(() => props.space, (space) => {
  personalMemoryOpen.value = space === userMemorySpaceId
}, { immediate: true })
const selectedSpace = computed({
  get: () => personalMemoryOpen.value ? userMemorySpaceId : datasetIdInput.value,
  set(space: string) {
    personalMemoryOpen.value = space === userMemorySpaceId
    if (personalMemoryOpen.value || space === datasetIdInput.value) return
    datasetIdInput.value = space
    void applyDataset()
  },
})
const knowledgeEmpty = computed(() => {
  const scope = adminOmniscient.value && omniscientQueryEnabled.value ? omniscient.value : status.value
  return scope?.success === true && scope.document_count === 0 && scope.chunk_count === 0 && memories.value.length === 0
})

const crossDatasetIds = computed(() => datasetOptions.value.map((item) => item.id))

const synonymEditorOpen = ref(false)
const synonymDraft = ref('')
const synonymSaving = ref(false)
const synonymMessage = ref('')
const qaPairsOpen = ref(false)
const qaPairsDraft = ref('')
const qaPairsSaving = ref(false)
const qaPairsMessage = ref('')
const qaPairItems = ref<Array<{ qa_id?: string; question: string; answer: string }>>([])
const gapsOpen = ref(false)
const gapsLoading = ref(false)
const gapMessage = ref('')
const queryGapItems = ref<Array<{ query?: string; count?: number }>>([])
const importInput = ref<HTMLInputElement | null>(null)
const transferMessage = ref('')
const apiKeysOpen = ref(false)
const apiKeyBusy = ref(false)
const apiKeyLabel = ref('')
const apiKeyMessage = ref('')
const newApiKey = ref('')
const apiKeyItems = ref<Array<{ token_id?: string; label?: string; prefix?: string; revoked_at?: string }>>([])

async function toggleApiKeys(): Promise<void> {
  apiKeysOpen.value = !apiKeysOpen.value
  apiKeyMessage.value = ''
  if (!apiKeysOpen.value) return
  await loadApiKeys()
}

async function loadApiKeys(): Promise<void> {
  try {
    const result = await knowledgeBaseApi.listApiKeys(activeDatasetId.value)
    apiKeyItems.value = result.success ? result.keys || [] : []
    if (!result.success) apiKeyMessage.value = result.message || '密钥加载失败'
  } catch {
    apiKeyMessage.value = '密钥加载失败'
  }
}

async function createApiKey(): Promise<void> {
  apiKeyBusy.value = true
  apiKeyMessage.value = ''
  try {
    const result = await knowledgeBaseApi.createApiKey(activeDatasetId.value, apiKeyLabel.value.trim())
    if (result.success) {
      newApiKey.value = result.key || ''
      apiKeyLabel.value = ''
      apiKeyMessage.value = '已生成，请立即复制保存'
      await loadApiKeys()
    } else {
      apiKeyMessage.value = result.message || '生成失败'
    }
  } catch {
    apiKeyMessage.value = '生成失败，请稍后重试'
  } finally {
    apiKeyBusy.value = false
  }
}

async function revokeApiKey(tokenId?: string): Promise<void> {
  if (!tokenId) return
  apiKeyBusy.value = true
  apiKeyMessage.value = ''
  try {
    await knowledgeBaseApi.revokeApiKey(activeDatasetId.value, tokenId)
    apiKeyMessage.value = '已回收'
    await loadApiKeys()
  } catch {
    apiKeyMessage.value = '回收失败，请稍后重试'
  } finally {
    apiKeyBusy.value = false
  }
}

async function exportDatasetJson(): Promise<void> {
  transferMessage.value = ''
  try {
    const data = await knowledgeBaseApi.exportDataset(activeDatasetId.value)
    if (data.success === false) {
      transferMessage.value = String(data.message || '导出失败')
      return
    }
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `${activeDatasetId.value}-knowledge.json`
    anchor.click()
    URL.revokeObjectURL(url)
    transferMessage.value = `已导出 ${Number(data.document_count || 0)} 篇资料`
  } catch {
    transferMessage.value = '导出失败，请稍后重试'
  }
}

function pickImportFile(): void {
  importInput.value?.click()
}

async function importDatasetFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  transferMessage.value = ''
  try {
    const payload = JSON.parse(await file.text()) as Record<string, unknown>
    const overwrite = window.confirm('导入将覆盖当前知识空间的资料与术语，确定继续？')
    if (!overwrite) return
    const result = await knowledgeBaseApi.importDataset(activeDatasetId.value, payload, true)
    if (result.success === false) {
      transferMessage.value = String(result.message || '导入失败')
      return
    }
    transferMessage.value = `已导入 ${Number(result.document_count || 0)} 篇资料`
    await refreshAll()
  } catch {
    transferMessage.value = '导入失败：文件不是有效的知识库导出'
  }
}

async function toggleQueryGaps(): Promise<void> {
  gapsOpen.value = !gapsOpen.value
  gapMessage.value = ''
  if (!gapsOpen.value) return
  gapsLoading.value = true
  try {
    const result = await knowledgeBaseApi.queryGaps(activeDatasetId.value, 20)
    queryGapItems.value = result.success ? result.gaps || [] : []
    if (!result.success) gapMessage.value = result.message || '知识缺口加载失败'
  } catch {
    gapMessage.value = '知识缺口加载失败'
  } finally {
    gapsLoading.value = false
  }
}

async function clearQueryGaps(): Promise<void> {
  gapMessage.value = ''
  try {
    const result = await knowledgeBaseApi.clearQueryGaps(activeDatasetId.value)
    if (result.success) {
      queryGapItems.value = []
      gapMessage.value = `已清空 ${result.removed ?? 0} 条缺口`
    } else {
      gapMessage.value = result.message || '清空失败'
    }
  } catch {
    gapMessage.value = '清空失败，请稍后重试'
  }
}

async function toggleSynonymEditor(): Promise<void> {
  synonymEditorOpen.value = !synonymEditorOpen.value
  synonymMessage.value = ''
  if (!synonymEditorOpen.value) return
  try {
    const result = await knowledgeBaseApi.synonyms(activeDatasetId.value)
    synonymDraft.value = formatSynonyms(result.synonyms || {})
  } catch {
    synonymMessage.value = '术语表加载失败'
  }
}

async function saveSynonyms(): Promise<void> {
  synonymSaving.value = true
  synonymMessage.value = ''
  try {
    const result = await knowledgeBaseApi.saveSynonyms(
      activeDatasetId.value,
      parseSynonyms(synonymDraft.value),
    )
    synonymMessage.value = result.success
      ? `已保存 ${result.count ?? 0} 组术语`
      : result.message || '保存失败'
  } catch {
    synonymMessage.value = '保存失败，请稍后重试'
  } finally {
    synonymSaving.value = false
  }
}

function formatQaPairs(pairs: Array<{ question?: string; answer?: string }>): string {
  return JSON.stringify(pairs.map((pair) => ({ question: pair.question || '', answer: pair.answer || '' })), null, 2)
}

async function toggleQaPairs(): Promise<void> {
  qaPairsOpen.value = !qaPairsOpen.value
  qaPairsMessage.value = ''
  if (!qaPairsOpen.value) return
  qaPairsDraft.value = ''
  try {
    const result = await knowledgeBaseApi.qaPairs(activeDatasetId.value)
    if (!result.success || !Array.isArray(result.pairs)) throw new Error('FAQ load failed')
    qaPairItems.value = result.pairs
    qaPairsDraft.value = formatQaPairs(qaPairItems.value)
  } catch {
    qaPairsMessage.value = '问答对加载失败'
  }
}

async function saveQaPairs(): Promise<void> {
  qaPairsSaving.value = true
  qaPairsMessage.value = ''
  try {
    const result = await knowledgeBaseApi.saveQaPairs(activeDatasetId.value, qaPairsDraft.value)
    qaPairItems.value = result.pairs || []
    qaPairsMessage.value = result.success
      ? `已保存 ${result.total ?? 0} 组问答`
      : result.message || '保存失败'
  } catch {
    qaPairsMessage.value = '保存失败，请稍后重试'
  } finally {
    qaPairsSaving.value = false
  }
}

const recall = usePersyRecallQuery({
  activeDatasetId,
  adminOmniscient,
  omniscientQueryEnabled,
  crossDatasetIds,
  refreshMemories,
  refreshGraph,
  onRecallCommitted: () => {
    inspectorTab.value = 'recall'
    mobileInspectorOpen.value = true
    viewMode.value = 'graph'
  },
})
const {
  queryText,
  querying,
  retrievalMode,
  expandSection,
  mmrLambda,
  crossDataset,
  feedbackRating,
  feedbackMessage,
  submitAnswerFeedback,
  queryMessage,
  queryError,
  answerText,
  answerSegments,
  lastQuery,
  resultChunks,
  recallState,
  queryKnowledge,
} = recall
const { grounding, answerGrounded } = recall

const sourceChunkState = usePersySourceChunks({ activeDatasetId })
const {
  canManage: canManageChunks,
  saving: chunkSaving,
  mutationError: chunkMutationError,
  toggle: toggleChunk,
  documentId: chunkDocumentId,
  documentLabel: chunkDocumentLabel,
  chunks: sourceChunks,
  total: chunkTotal,
  loading: chunkLoading,
  loadingMore: chunkLoadingMore,
  error: chunkError,
  open: openSourceChunks,
  loadMore: loadMoreChunks,
} = sourceChunkState
watch(loadingSources, (loading) => {
  if (loading) { selectedNode.value = null; sourceChunkState.reset() }
}, { flush: 'sync' })

function openDocument(doc: KnowledgeBaseDocument): void {
  selectDocument(doc)
  void openSourceChunks(doc)
}

function openCitedDocument(citation: KnowledgeBaseCitation): void {
  if (!citation.document_id || !citation.dataset_id) return
  inspectorTab.value = 'chunks'
  mobileInspectorOpen.value = true
  void openSourceChunks({ document_id: citation.document_id, source: citation.source_url || citation.source }, citation.dataset_id)
}

function openRecallChunk(chunk: { source?: string; metadata?: Record<string, unknown> }): void {
  const documentId = String(chunk.metadata?.document_id || '')
  if (!documentId) return
  inspectorTab.value = 'chunks'
  mobileInspectorOpen.value = true
  void openSourceChunks({ document_id: documentId, source: chunk.source || documentId })
}

// selectNode / selectMemory 与 usePersyMemoryGovernance 互为初始化依赖，保留在此（与拆分前同为提升函数声明）
function dropKnowledgeFile(event: DragEvent): void {
  const file = event.dataTransfer?.files?.[0]
  if (file) importDrawer.value?.openWithFile(file)
}

function selectNode(node: KnowledgeGraphNode): void {
  selectedNode.value = node
  memoryEditing.value = false
  memoryMessage.value = ''
  inspectorTab.value = 'node'
  mobileInspectorOpen.value = true
}

function selectMemory(memory: PersyMemoryRecord): void {
  const graphNode = graph.value?.nodes.find((node) => String(node.metadata?.memory_id || '') === memory.memory_id)
  selectNode(
    graphNode || {
      id: `memory:${memory.memory_id}`,
      label: memory.statement,
      type: 'memory',
      summary: memory.statement,
      strength: memory.strength,
      metadata: {
        memory_id: memory.memory_id,
        status: memory.status,
        scope: memory.scope,
      },
    },
  )
}

const governance = usePersyMemoryGovernance({
  activeDatasetId,
  memories,
  selectedNode,
  refreshMemories,
  refreshGraph,
  selectMemory,
  setIngestMessage: (message) => {
    ingestMessage.value = message
  },
})
const {
  mutatingMemory, memoryEditing, memoryMessage, memoryDraftSubject, memoryDraftPredicate, memoryDraftObject,
  memoryEntityTypes, memoryDraftSubjectType, memoryDraftObjectType, memoryDraftCardinality,
  memoryDraftEffectiveFrom, memoryDraftEffectiveUntil,
  selectedMemory, orderedMemories, pendingMemoryCount, activeMemoryCount,
  startMemoryEdit, cancelMemoryEdit, confirmMemory, rejectMemory, saveMemoryEdit, deleteMemory,
} = governance

const { filteredNodes, selectedNodeFacts } = usePersyKnowledgeInspector({ knowledgeNodes, nodeFilter, selectedNode, selectedMemory })

const {
  applyDataset, openImport, handleIngested, openPendingMemories, selectDocument, deleteDocument,
  askAboutSelectedNode, handleOnboardingAction, resetGraphView,
} = usePersyKnowledgeInteractions({ ui, data, recall, governance, selectNode, selectMemory })

onMounted(() => {
  void refreshAll()
})

// 页面被 keep-alive 缓存：从对话清空知识库/模板后切回来时必须重新取数，
// 否则会继续展示清空前的内容。
let _activatedBefore = false
onActivated(() => {
  personalMemoryOpen.value = props.space === userMemorySpaceId
  if (!_activatedBefore) {
    _activatedBefore = true
    return
  }
  void refreshAll()
})
</script>

<style scoped src="./persy-knowledge/persy-knowledge.css"></style>
