// Services screen (T152): the onboarded services the user may see, each linking to its settings.
import { useQuery } from "@tanstack/react-query";

import { fetchServices, serviceHref, servicesQueryKey } from "./api";

export function ServiceList() {
  const services = useQuery({ queryKey: servicesQueryKey, queryFn: () => fetchServices() });
  return (
    <section aria-labelledby="services-heading">
      <h2 id="services-heading">Services</h2>
      {services.isPending ? (
        <p role="status">Loading services…</p>
      ) : services.isError ? (
        <p role="alert">The services could not be loaded.</p>
      ) : services.data.length === 0 ? (
        <p>No services are visible to you.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th scope="col">Service</th>
              <th scope="col">Key</th>
              <th scope="col">Posting mode</th>
              <th scope="col">Onboarding</th>
              <th scope="col">Kill switch</th>
            </tr>
          </thead>
          <tbody>
            {services.data.map((service) => (
              <tr key={service.key}>
                <th scope="row">
                  <a href={serviceHref(service.key)}>{service.displayName}</a>
                </th>
                <td>{service.key}</td>
                <td>{service.postingMode}</td>
                <td>{service.enabled ? "Complete" : "In progress"}</td>
                <td>{service.killSwitchActive === true ? "Active" : "Inactive"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
