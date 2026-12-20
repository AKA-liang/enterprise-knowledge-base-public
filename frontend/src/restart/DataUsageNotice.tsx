import { ShieldCheck } from "lucide-react";

export function DataUsageSummary({ registering }: { registering: boolean }) {
  return <aside className="restart-data-summary" aria-label="数据使用简要告知">
    <ShieldCheck aria-hidden="true" size={18} />
    <p>{registering
      ? "注册信息用于建立独立账号及审核单位归属。联系方式由你选填，注册不会自动取得资料访问权。"
      : "访客通过随机会话使用公开资料。安全防护会记录 IP 和操作元数据，安全日志默认保留 30 天，管理员可调整。"}
      {" "}提问会使用已配置的模型服务。<a href="#data-usage">查看数据使用说明</a>
    </p>
  </aside>;
}

export function DataUsageNotice() {
  return <footer className="restart-app restart-data-usage" aria-label="数据使用说明入口">
    <details id="data-usage">
      <summary><ShieldCheck aria-hidden="true" size={16} />数据使用说明</summary>
      <div className="restart-data-usage-body">
        <h2>账号与访问</h2>
        <p>客户注册时提供的用户名、密码及选填联系方式用于账号服务；单位归属须另行申请审核。资料访问始终按当前账号和授权判断，注册或阅读本说明不会增加访问权限。</p>
        <h2>访客会话与安全日志</h2>
        <p>公开入口使用随机访客会话，不使用设备指纹追踪真实身份。为安全防护记录 IP、随机会话标识、请求时间、操作类型及处理结果等元数据，不将提问、搜索词或资料正文写入安全日志。</p>
        <p>安全日志默认保留 30 天，系统管理员可调整期限，到期按原记录时间清理。查看安全日志还须获得独立查看授权。</p>
        <h2>提问与模型处理</h2>
        <p>问答会把本次问题及必要的当前有权资料片段交给已配置的模型服务处理。请勿提交与查询无关的个人或敏感信息。回答和引用仍受当前权限、版本及清除规则约束。</p>
        <p>客户和访客不能主动联网；员工仅在主动开启联网后，向配置的联网服务发送明确的问题或关键词。库内正文、附件和内部记录不会自动作为联网请求外发。</p>
        <p>本说明介绍服务的数据使用方式。实际服务商和运行安排可向提供本服务的企业管理员了解。</p>
      </div>
    </details>
  </footer>;
}
