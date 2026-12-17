import { useState } from 'react'
import { ArrowUpOutlined, DeleteOutlined, PlusOutlined } from '@ant-design/icons'
import { App, Button, Flex, Input, Select, Table, Typography, Upload } from 'antd'
import { batchLimit, downloadTemplate, maxBytes, saveFile, type BatchAccount } from '../../api/adminImport'

export function TemplateInput({ file, onChange, disabled, onInspect, onManual }: {
  onInspect: () => void
  onManual: () => void
  file: File | null
  onChange: (file: File | null) => void
  disabled: boolean
}) {
  const { message } = App.useApp()
  const [loading, setLoading] = useState(false)
  async function download() {
    setLoading(true)
    try {
      saveFile(await downloadTemplate(), '账号导入模板.csv')
    } catch {
      void message.error('模板下载失败，请重试')
    } finally {
      setLoading(false)
    }
  }
  function select(candidate: File) {
    if (!/\.(csv|xlsx)$/i.test(candidate.name) || !candidate.size || candidate.size > maxBytes) {
      onChange(null)
      void message.error('请选择非空的 CSV 或 XLSX 文件，大小不超过 512 KiB')
    } else onChange(candidate)
    return Upload.LIST_IGNORE
  }
  return <Flex vertical style={{ maxWidth: 848, margin: '0 auto' }}>
    <Upload.Dragger
      accept=".csv,.xlsx" maxCount={1} disabled={disabled} beforeUpload={select}
      style={{ background: '#f5f7fa', border: '1px solid #ccd9ec', borderRadius: 10 }}
      fileList={file ? [{ uid: 'template', name: file.name, size: file.size }] : []}
      onRemove={() => onChange(null)}
    >
      <Flex vertical align="center" gap={14} style={{
        minHeight: 'clamp(132px, 40vh - 138px, 222px)',
        padding: 'clamp(6px, 6vh - 36px, 18px) 12px',
      }}>
        <ArrowUpOutlined style={{ fontSize: 36, color: '#1677ff', marginBottom: 6 }} />
        <Typography.Text strong style={{ fontSize: 18 }}>点击上传或拖放文件到此处</Typography.Text>
        <Typography.Text type="secondary">支持 CSV、XLSX，最多 500 人，文件不超过 512 KiB</Typography.Text>
      </Flex>
    </Upload.Dragger>
    <Typography.Text type="secondary" style={{
      margin: 'clamp(12px, 12vh - 72px, 36px) 0 clamp(10px, 8vh - 46px, 26px)',
    }}>
      仅支持教师和学生。请保留账号、姓名、角色三列，账号列使用文本格式。
    </Typography.Text>
    <Flex align="center" justify="space-between" gap={12} wrap>
      <Button style={{ minWidth: 120 }} loading={loading} onClick={download}>下载模板</Button>
      <Flex wrap gap={12}>
        <Button type="link" disabled={disabled} onClick={onManual}>手动录入</Button>
        {file ? <Button type="primary" style={{ minWidth: 124 }} loading={disabled} onClick={onInspect}>开始预检</Button> :
          <Upload accept=".csv,.xlsx" beforeUpload={select} disabled={disabled} showUploadList={false}>
            <Button type="primary" style={{ minWidth: 124 }} disabled={disabled}>选择文件</Button>
          </Upload>}
      </Flex>
    </Flex>
  </Flex>
}

export type Draft = BatchAccount & { key: number }

export function ManualInput({ rows, onChange, disabled }: {
  rows: Draft[]
  onChange: (rows: Draft[]) => void
  disabled: boolean
}) {
  const [page, setPage] = useState(1)
  const current = Math.min(page, Math.ceil(rows.length / 10))
  function update(row: Draft, patch: Partial<BatchAccount>) {
    onChange(rows.map(item => item.key === row.key ? { ...item, ...patch } : item))
  }
  return <Flex vertical gap={16}>
    <Typography.Text type="secondary">每行一人，最多 500 人。账号可使用英文字母、数字、下划线、点或短横线。</Typography.Text>
    <Table<Draft> dataSource={rows} size="small" scroll={{ x: 580 }}
      pagination={{ current, pageSize: 10, onChange: setPage, hideOnSinglePage: true, showSizeChanger: false }}
      columns={[
        { title: '序号', width: 60, render: (_, __, index) => (current - 1) * 10 + index + 1 },
        ...(['account', 'display_name'] as const).map((field, index) => {
          const label = index ? '姓名' : '账号'
          return {
            title: label,
            render: (_: unknown, row: Draft, i: number) => <Input
              aria-label={`第 ${(current - 1) * 10 + i + 1} 行${label}`} placeholder={'请输入' + label}
              value={row[field]} maxLength={64} autoComplete="off" disabled={disabled}
              onChange={event => update(row, { [field]: event.target.value })}
            />,
          }
        }),
        { title: '角色', width: 130, render: (_, row, index) =>
          <Select<BatchAccount['role']> aria-label={`第 ${(current - 1) * 10 + index + 1} 行角色`}
            style={{ width: '100%' }} value={row.role} disabled={disabled}
            options={[{ value: 'student', label: '学生' }, { value: 'teacher', label: '教师' }]}
            onChange={role => update(row, { role })} /> },
        { title: '操作', width: 72, render: (_, row, index) =>
          <Button type="text" danger disabled={disabled || rows.length === 1}
            aria-label={`删除第 ${(current - 1) * 10 + index + 1} 行`} icon={<DeleteOutlined />}
            onClick={() => onChange(rows.filter(item => item.key !== row.key))} /> },
      ]}
    />
    <Button type="dashed" icon={<PlusOutlined />} disabled={disabled || rows.length >= batchLimit}
      onClick={() => {
        onChange([...rows, { key: rows[rows.length - 1].key + 1, account: '', display_name: '', role: 'student' }])
        setPage(Math.ceil((rows.length + 1) / 10))
      }}>添加一行</Button>
  </Flex>
}
