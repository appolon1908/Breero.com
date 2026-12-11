export const legalBusiness = {
  brand: "Breero.com",
  operator: "Breero LLC",
  supportEmail: "support@breero.com",
  supportPhone: "+1 (888) 383-7178",
  supportPhoneHref: "tel:+18883837178",
} as const;

// Do not describe BREERO as a registered DBA unless corporate records establish that status.
export const legalIdentity = `BREERO, operated by ${legalBusiness.operator}`;
