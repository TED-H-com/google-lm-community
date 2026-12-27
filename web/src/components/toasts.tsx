import { Toaster, toast as notify } from "sonner";
import { useI18n } from "../app/i18n";
export const toast = {
  success: notify.success,
  error: (message: string) => notify.error(message, { duration: Infinity }),
};
export function Notifications() {
  const { t } = useI18n();
  return (
    <Toaster
      position="bottom-right"
      closeButton
      containerAriaLabel={t("app.notifications")}
      customAriaLabel={t("app.notifications")}
      toastOptions={{ closeButtonAriaLabel: t("common.close") }}
    />
  );
}
