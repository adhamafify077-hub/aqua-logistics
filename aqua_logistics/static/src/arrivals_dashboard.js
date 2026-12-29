import { Component, onWillStart, onWillUpdateProps, proxy, t, usePlugin, useProps } from "@odoo/owl";
import { ORM } from "@web/core/orm_plugin";
import { registry } from "@web/core/registry";
import { ListRenderer } from "@web/views/list/list_renderer";
import { listView } from "@web/views/list/list_view";

export class ArrivalsDashboard extends Component {
    static template = "aqua_logistics.ArrivalsDashboard";

    orm = usePlugin(ORM);
    props = useProps({ domain: t.array() });

    setup() {
        this.state = proxy({ data: {} });
        onWillStart(() => this.load(this.props.domain));
        onWillUpdateProps((nextProps) => this.load(nextProps.domain));
    }

    async load(domain) {
        this.state.data = await this.orm.call("aqua.container", "retrieve_arrivals_dashboard", [
            domain,
        ]);
    }
}

export class ArrivalsListRenderer extends ListRenderer {
    static template = "aqua_logistics.ArrivalsListRenderer";
    static components = { ...ListRenderer.components, ArrivalsDashboard };
}

registry.category("views").add("aqua_arrivals_list", {
    ...listView,
    Renderer: ArrivalsListRenderer,
});
