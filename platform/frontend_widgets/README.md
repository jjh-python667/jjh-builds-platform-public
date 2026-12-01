# DevPulse 静态站接入

托管脚本后，在页面加上以下标记。将示例地址换成 DevPulse 的 HTTPS 地址，并将静态站源加入服务端 CORS 白名单。浏览器仅调用公共接口。

```html
<script src="/devpulse-client.js" data-api-base="https://YOUR-DEVPULSE-ORIGIN" defer></script>
<span data-devpulse-status role="status">正在获取状态…</span>
<form data-devpulse-contact>
  <label>姓名 <input name="name" required maxlength="100"></label>
  <label>联系方式 <input name="contact" required maxlength="200"></label>
  <label>留言 <textarea name="message" required maxlength="4000"></textarea></label>
  <button type="submit">发送</button>
</form>
```

脚本会自动上报访问。联系表单会自动加入蜜罐和发送反馈。徽章的
`data-devpulse-status` 会更新为服务端状态的小写值，或在不可用时更新为 `unavailable`。
