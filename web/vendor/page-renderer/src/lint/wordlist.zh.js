// Taiwan Traditional Chinese: authored here; no conversion of stored text.
export const ZH_LIGHT_VERBS = Object.freeze([
  { re: /進行(?![中時])了?([\p{Script=Han}]{2})/gu, label: '進行' },
  { re: /(?:加以|予以)([\p{Script=Han}]{2})/gu, label: '加以／予以' },
]);
export const ZH_CLICHES = Object.freeze([
  '賦能', '閉環', '底層邏輯', '綜上所述', '總而言之', '值得注意的是', '希望對你有幫助',
]);
export const ZH_WORDS = Object.freeze([
  { re: /默認|預設值為缺省/g, suggestion: '預設' },
  { re: /登陸(?=帳|系統|頁面)/g, suggestion: '登入' },
  { re: /文件夾/g, suggestion: '資料夾' },
  { re: /軟件/g, suggestion: '軟體' },
  { re: /信息/g, suggestion: '資訊' },
  { re: /點擊/g, suggestion: '點選' },
  { re: /布署/g, suggestion: '部署' },
  { re: /儘快/g, suggestion: '寫出確切期限' },
]);
