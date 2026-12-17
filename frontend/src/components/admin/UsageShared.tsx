import { Alert, Button, Typography } from 'antd'
import type { UsageRecord } from '../../api/adminUsage'

function userLabel(row: Pick<UsageRecord, 'account' | 'user_id' | 'display_name'>) {
  return row.display_name || row.account || row.user_id || '系统调用'
}

export function UserCell({ row }: { row: Pick<UsageRecord, 'account' | 'user_id' | 'display_name'> }) {
  return <div>{userLabel(row)}
    {row.display_name && row.account && <div><Typography.Text type="secondary">
      {row.account}
    </Typography.Text></div>}
  </div>
}

export function Failure({ retry }: { retry: () => void }) {
  return <Alert type="error" showIcon title="加载失败，请重试"
    action={<Button size="small" onClick={retry}>重试</Button>} />
}
