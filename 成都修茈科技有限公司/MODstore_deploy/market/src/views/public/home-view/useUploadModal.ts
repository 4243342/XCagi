import { ref } from 'vue'
import { api } from '@/api'

export function useUploadModal() {
  const showUploadModal = ref(false)
  const emptyForm = () => ({
    name: '',
    description: '',
    industry: '',
    price: 0,
    license_scope: 'personal',
    origin_type: 'original',
    ip_risk_level: 'low',
  })
  const uploadForm = ref(emptyForm())
  const uploadFile = ref<File | null>(null)
  const uploadError = ref('')
  const uploadSuccess = ref('')
  const uploading = ref(false)

  function openUpload() {
    if (uploading.value) return
    uploadSuccess.value = uploadError.value = ''
    uploadFile.value = null
    showUploadModal.value = true
  }

  function handleFileChange(event: Event) {
    const input = event.target as HTMLInputElement | null
    uploadFile.value = input?.files?.[0] ?? null
  }

  async function uploadEmployee() {
    if (uploading.value) return
    if (!uploadFile.value) {
      uploadError.value = '请选择员工包文件'
      return
    }

    uploadError.value = ''
    uploadSuccess.value = ''
    uploading.value = true

    try {
      const paid = Number(uploadForm.value.price || 0) > 0
      const risky = ['derivative', 'collaboration', 'fan_linkage', 'suspected_plagiarism'].includes(uploadForm.value.origin_type)
        || ['medium', 'high'].includes(uploadForm.value.ip_risk_level)
      if (paid && uploadForm.value.license_scope !== 'commercial') {
        throw new Error('收费商品必须选择商业授权')
      }
      if (risky && (paid || uploadForm.value.license_scope === 'commercial')) {
        throw new Error('疑似抄袭、二创、联动或中高风险素材只能免费或限制个人使用')
      }
      // 生成唯一的包ID和版本号
      const pkgId = `employee_${Date.now()}_${Math.floor(Math.random() * 1000)}`
      const version = '1.0.0'

      const metadata = {
        id: pkgId,
        version: version,
        name: uploadForm.value.name,
        description: uploadForm.value.description,
        artifact: 'employee_pack',
        material_category: 'ai_employee',
        license_scope: uploadForm.value.license_scope,
        origin_type: uploadForm.value.origin_type,
        ip_risk_level: uploadForm.value.ip_risk_level,
        industry: uploadForm.value.industry || '通用',
        commerce: {
          price: uploadForm.value.price
        }
      }

      const result = await api.uploadPackage(metadata, uploadFile.value)
      if (!result || typeof result !== 'object' || !('ok' in result) || result.ok !== true ||
          !('public_listing' in result) || typeof result.public_listing !== 'boolean') {
        throw new Error('未收到有效上传回执，请先核对目录记录。')
      }
      uploadSuccess.value = result.public_listing ? '已公开上架' : '已上传，未公开上架'
      uploadForm.value = emptyForm()
      uploadFile.value = null
    } catch (error) {
      uploadError.value = (error as Error)?.message || '上传失败，请重试'
    } finally {
      uploading.value = false
    }
  }

  return {
    showUploadModal,
    uploadForm,
    openUpload,
    uploadError,
    uploadSuccess,
    uploading,
    handleFileChange,
    uploadEmployee,
  }
}
